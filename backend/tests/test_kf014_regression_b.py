"""KF-014 independent regression checks. Fresh local schemas, synthetic cases only."""

from uuid import uuid4

import httpx
import pytest
import test_eval_api
import test_reviewed as reviewed_chat
import test_turns
from test_retention import login
from test_retention_boundary import client

from knowflow import agents, deepseek, dispatcher, gateway
from knowflow.db import db, digest

api = test_turns.api
setup = reviewed_chat.setup
eval_api = test_eval_api.api
TRIP = "去上海出差住两晚，住宿标准是多少，需提前申请吗？请起草申请。"


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    monkeypatch.setenv("KF_DEMO", "1")
    monkeypatch.setenv("KF_AUDIT_OFF", "0")
    monkeypatch.delenv("KF_DRILL", raising=False)
    monkeypatch.setattr(deepseek, "_post", lambda *_: pytest.fail("network disabled"))
    with gateway.worker_transport():
        yield


@pytest.mark.parametrize("api", [True], indirect=True)
@pytest.mark.parametrize("repeat", [False, True])
def test_r13_same_amount_second_review(api, monkeypatch, repeat):
    publish = dispatcher.publish
    monkeypatch.setenv("KF_DRILL", "wrong_row")
    observed = []
    original_retrieve = agents.retrieve
    hits = []

    def capture(turn, plan):
        hits[:] = original_retrieve(turn, plan)
        return hits

    def inspect(t, plan, candidates, *args):
        with db() as c:
            candidate = next(r for r in candidates if r["key"] == "limit")
            wrong = next(r for r in hits if agents.table(r, "上海", "A") == 600)
            if repeat:
                candidate["chunk"] = wrong["chunk_id"]
            row = c.execute(
                "SELECT locator FROM chunks WHERE chunk_id=%s", (candidate["chunk"],)
            ).fetchone()
            observed.append(row["locator"])
        return publish(t, plan, candidates, *args)

    monkeypatch.setattr(agents, "retrieve", capture)
    monkeypatch.setattr(dispatcher, "publish", inspect)
    result = test_turns.ask(api, TRIP)
    assert [x.rsplit(":", 1)[-1] for x in observed] == ["C7", "C7" if repeat else "C8"]
    assert result["revision"] == 2
    fields = result["draft"]["fields"]
    assert "2 个工作日" in fields["notice"]
    if repeat:
        assert fields["limit"] is None and result["state"] == "partial"
        assert "1200 元" not in str(result["claims"])
        assert "600 元" not in str(result["claims"])
    else:
        assert "1200 元" in fields["limit"] and result["state"] == "published"
    with db() as c:
        rows = c.execute(
            "SELECT revision,status FROM reviews ORDER BY revision"
        ).fetchall()
        assert [r["status"] for r in rows] == ["returned", "approved"]
        assert c.execute("SELECT count(*) n FROM tool_receipts").fetchone()["n"] == 1
        print("R13", result["turn_id"], observed, rows, result["state"])


@pytest.mark.parametrize("fault", ["review_timeout", "invalid"])
def test_r14_pending_and_detail_never_expose_unreviewed(api, monkeypatch, fault):
    from knowflow import reviewed

    a, sid = api
    path = f"sessions/{sid}/messages"
    generate = dispatcher.generation.generate
    samples = []
    marker = "B14_DRAFT"

    def capture(*args):
        items, pending = generate(*args)
        assert items
        for item in items:
            item["text"] += marker
        history = a.get(path).raise_for_status()
        samples.append(history.text)
        tid = history.json()["items"][-1]["turn_id"]
        progress = a.get("turns/" + tid).raise_for_status()
        assert progress.json()["state"] == "running" and not progress.json()["claims"]
        samples.append(progress.text)
        return items, pending

    with monkeypatch.context() as m:
        m.setattr(dispatcher.generation, "generate", capture)
        if fault == "invalid":
            m.setattr(reviewed, "verified", lambda *_: {"invalid": True})
        else:
            m.setenv("KF_DRILL", fault)
        result = test_turns.ask(api, TRIP)
    assert samples and result["state"] == "sources_only"
    assert result["citations"]
    for row in result["citations"]:
        a.get("citations/" + row["citation_id"]).raise_for_status()
    samples.extend(
        [
            str(result),
            a.get(path).raise_for_status().text,
            a.get("traces/" + result["trace_id"]).raise_for_status().text,
        ]
    )
    assert all(marker not in x for x in samples)
    with db() as c:
        assert not any(
            c.execute("""SELECT
            (SELECT count(*) FROM publications) pub,
            (SELECT count(*) FROM draft_fields) fields,
            (SELECT count(*) FROM generated_summaries) generated,
            (SELECT count(*) FROM summaries) snapshots""")
            .fetchone()
            .values()
        )
        for x in c.execute("SELECT claim_id FROM claims").fetchall():
            assert a.get("reports/" + x["claim_id"]).status_code == 404
    fresh = test_turns.ask(api, TRIP)
    assert fresh["state"] == "published"
    print("R14", result["turn_id"], fault, len(samples), fresh["turn_id"])


def test_r17_saved_and_late_turn_after_identity_change(api):
    a, sid = api
    first = test_turns.ask(api, TRIP)
    draft = "drafts/" + first["draft"]["draft_id"]
    marker = "B17_SAVED"
    a.patch(
        draft,
        json={
            "request_id": "save17",
            "turn_id": first["turn_id"],
            "expected_draft_revision": 1,
            "fields": {"purpose": marker},
        },
    ).raise_for_status()
    citation = "citations/" + first["citations"][0]["citation_id"]
    a.get(citation).raise_for_status()
    history = f"sessions/{sid}/messages"
    pending = a.post(
        history, json={"request_id": "late17", "question": "改成杭州呢？"}
    ).json()
    task = dispatcher.take()
    assert task["turn_id"] == pending["turn_id"]
    login(a, "restricted")
    dispatcher.dispatch(task)
    for path in [history, draft, citation, "turns/" + pending["turn_id"]]:
        response = a.get(path)
        assert response.status_code == 404 and marker not in response.text
    assert sid not in a.get("sessions").text
    other = a.post("sessions", json={}).raise_for_status().json()["session_id"]
    own = test_turns.ask((a, other), "VPN 2.1 登录超时")
    assert own["state"] == "published" and marker not in str(own)
    login(a, "employee")
    assert marker in a.get(history).raise_for_status().text
    assert a.get(f"sessions/{other}/messages").status_code == 404
    print("R17", sid, other, pending["turn_id"])


def test_r24_rollback_while_provider_waits(setup, monkeypatch):
    a, vid = setup
    primary = deepseek.MODELS[0]
    reviewed_chat.approve(a, vid, [primary])
    with client("admin") as admin, client("restricted") as restricted:
        path = "prompts/review/"

        def activate(new, old):
            return admin.post(
                path + "activate",
                json={
                    "version": new,
                    "expected_version": old,
                    "request_id": str(uuid4()),
                },
            )

        for n in range(2, 8):
            created = admin.post(
                path + "versions",
                json={
                    "request_id": str(uuid4()),
                    "parent_version": n - 1,
                    "content": "【严格核对】" if n == 7 else f"本地审核规则 {n}",
                },
            )
            assert created.raise_for_status().json()["version"] == n
            activate(n, n - 1).raise_for_status()
        assert activate(5, 6).status_code == 409
        outputs = []

        def respond(body, key, timeout):
            outputs.append(body["messages"][0]["content"])
            if len(outputs) == 1:
                activate(6, 7).raise_for_status()
            return reviewed_chat.mock(body)

        monkeypatch.setattr(deepseek, "_post", respond)
        snapshots = []
        for n in [7, 6]:
            answer = reviewed_chat.ask(a, primary)
            assert answer["state"] == "published"
            ref = "traces/" + answer["trace_id"]
            assert restricted.get(ref).status_code == 403
            trace = a.get(ref).raise_for_status().json()
            versions = {r["role"]: r["version"] for r in trace["prompts"]}
            assert versions.pop("review") == n
            snapshots.append(versions)
            print("R24", answer["turn_id"], n, versions)
        assert snapshots[0] == snapshots[1]
        assert ["再次核对每个数字" in msg for msg in outputs] == [True, False]


def test_r21_r22_feedback_group_and_preserved_results(api):
    employee, sid = api
    test_turns.ask(api, "VPN 2.1 登录超时")
    msg = (
        employee.get(f"sessions/{sid}/messages").raise_for_status().json()["items"][-1]
    )
    path = "messages/" + msg["message_id"] + "/feedback"
    ids = []
    for rating, note in [
        ("up", ""),
        ("down", ""),
        ("correction", "13812345678 登录超时"),
        ("correction", "登录时间过长"),
        ("correction", "请核实冻结题"),
    ]:
        item = {"request_id": str(uuid4()), "rating": rating, "correction": note}
        saved = employee.post(path, json=item).raise_for_status().json()
        assert employee.post(path, json=item).json() == saved
        ids.append("feedback/" + saved["feedback_id"])
    with client("evaluator") as qc:
        visible = qc.get("feedback").raise_for_status()
        assert visible.json()["total"] == 5 and "13812345678" not in visible.text
        dataset = (
            qc.post(
                "datasets",
                json={
                    "request_id": "hold",
                    "name": "B21合成冻结替身",
                    "purpose": "regression",
                },
            )
            .raise_for_status()
            .json()
        )
        frozen = (
            qc.post(
                "datasets/" + dataset["dataset_id"] + "/versions",
                json={
                    "request_id": "freeze",
                    "cases": [
                        {
                            "question": "橙岭车队停车票交给哪个部门核销？",
                            "evidence": "交给财务中心",
                        }
                    ],
                },
            )
            .raise_for_status()
            .json()
        )

        def snapshot():
            with db() as c:
                return digest(
                    c.execute(
                        """SELECT dataset_revision,cases,content_digest
                    FROM dataset_versions WHERE dataset_id IN ('kf-core',%s)
                    ORDER BY dataset_id""",
                        (dataset["dataset_id"],),
                    ).fetchall()
                )

        before = snapshot()

        def approve(ix, q, evidence):
            return qc.post(
                ids[ix] + "/review",
                json={
                    "request_id": str(uuid4()),
                    "decision": "adopted",
                    "reason": "人工核实",
                    "question": q,
                    "evidence": evidence,
                },
            )

        rewrite = approve(4, "橙岭车队的停车票应交给哪个部门核销？", "交给财务中心")
        first = (
            approve(2, "VPN 2.1 登录超时如何处理？", "检查代理设置")
            .raise_for_status()
            .json()
        )
        assert frozen["dataset_revision"] != first["dataset_revision"]
        duplicate = approve(3, "VPN 2.1 连接登录太久怎么办？", "检查代理设置")
        print("R21", duplicate.status_code, rewrite.status_code, before, snapshot())
        assert before == snapshot()
        assert (duplicate.status_code, rewrite.status_code) == (409, 409)
        assert (
            qc.post(ids[3] + "/retests", json={"request_id": "unapproved"}).status_code
            == 409
        )

        def retry():
            r = (
                qc.post(ids[2] + "/retests", json={"request_id": str(uuid4())})
                .raise_for_status()
                .json()
            )
            return "evaluations/runs/" + r["run_id"]

        old = retry()
        original = qc.get(old).raise_for_status().json()
        assert original["status"] == "completed"
        assert original["summary"]["metrics"]["answer_accuracy"]["value"] is None
        case = old + "/cases/REG001"
        qc.post(
            case + "/reviews",
            json={
                "request_id": "wait",
                "expected_review_revision": 0,
                "verdict": "pending",
                "reason": "需第三方复验",
            },
        ).raise_for_status()
        reviewed = qc.get(case).raise_for_status().json()
        new = retry()
        assert new != old and qc.get(new).json()["status"] == "completed"
        assert reviewed == qc.get(case).json()
        with db() as c:
            c.execute(
                "INSERT INTO access_rules VALUES('b22','eval','user','evaluator','read','deny')"
            )
        assert qc.get(case).status_code == 403
        print("R22", old, new, reviewed["reviews"][0]["verdict"])


def test_r23_mixed_profiles_not_comparable(eval_api):
    from knowflow.cases.runs import enqueue

    qc, _ = eval_api
    with db() as c:
        row = c.execute(
            "SELECT dataset_revision,cases FROM dataset_versions WHERE dataset_id='kf-core'"
        ).fetchone()
        batch = enqueue(c, "evaluator", row["dataset_revision"], "rerank", row["cases"])
        c.execute(
            """UPDATE evaluation_runs SET config_snapshot=config_snapshot ||
            '{"reranker_profile":"other-ranker","embedding_profile":"other-embed"}'::jsonb
            WHERE run_id=%s""",
            (batch["run_id"],),
        )
    result = (
        qc.get("/evaluations/comparisons/" + batch["comparison_id"])
        .raise_for_status()
        .json()
    )
    print("R23", batch["comparison_id"], result["reason"])
    assert result["paired"] is None
    assert "向量" in result["reason"] and "重排" in result["reason"]


def test_r23_unpriced_before_attempt(setup, monkeypatch):
    model = deepseek.MODELS[0]
    monkeypatch.delitem(deepseek.RATES, model)
    state = deepseek.status(model)
    assert not state["enabled"] and "单价" in state["reason"]
    with db() as c:
        assert (
            c.execute("SELECT count(*) n FROM deepseek_attempts").fetchone()["n"] == 0
        )


def test_r23_price_removed_before_receipt(setup, monkeypatch):
    a, vid = setup
    primary = deepseek.MODELS[0]
    reviewed_chat.approve(a, vid, [primary])

    def respond(body, key, timeout):
        monkeypatch.delitem(deepseek.RATES, primary)
        return reviewed_chat.mock(body)

    monkeypatch.setattr(deepseek, "_post", respond)
    answer = reviewed_chat.ask(a, primary)
    assert answer["usage"]["cost"] is None and answer["usage"]["tokens"] == 235
    assert answer["state"] == "sources_only"
    with db() as c:
        assert deepseek._ledger(c) == (0, 11264)
    print("R23", answer["turn_id"], answer["usage"])


def test_r23_timeout_retry_and_cost(setup, monkeypatch):
    a, vid = setup
    reviewed_chat.approve(a, vid, deepseek.MODELS)

    def respond(body, key, timeout):
        if body["model"] == deepseek.MODELS[0]:
            raise httpx.ReadTimeout("local fixture")
        return reviewed_chat.mock(body)

    monkeypatch.setattr(deepseek, "_post", respond)
    answer = reviewed_chat.ask(a, deepseek.MODELS[0], fallback=True)
    usage = answer["usage"]
    attempts = usage["attempts"]
    assert [r["status"] for r in attempts] == ["timeout", "ok"]
    assert all(r["duration_ms"] is not None for r in attempts)
    assert usage["tokens"] is None and usage["cost"] is None
    assert attempts[1]["prompt_tokens"] + attempts[1]["completion_tokens"] == 235
    assert answer["model"] == deepseek.MODELS[1]
    print("R23", answer["turn_id"], usage)


def test_r19_audit_outage_at_fallback_and_export_stop(setup, monkeypatch):
    a, vid = setup
    reviewed_chat.approve(a, vid, deepseek.MODELS)
    generate = deepseek.generate
    sent = []
    monitored = []

    def provider(body, key, timeout):
        sent.append(body["model"])
        if len(sent) == 1:
            return httpx.Response(429)
        return reviewed_chat.mock(body)

    def auditing(**kwargs):
        if kwargs["model"] == deepseek.MODELS[1]:
            with monkeypatch.context() as m:
                m.setenv("KF_AUDIT_OFF", "1")
                result = generate(**kwargs)
        else:
            result = generate(**kwargs)
        monitored.append(result["status"])
        return result

    monkeypatch.setattr(deepseek, "_post", provider)
    monkeypatch.setattr(deepseek, "generate", auditing)
    reply = reviewed_chat.ask(a, deepseek.MODELS[0], fallback=True)
    assert monitored == ["rate_limited", "denied"] and sent == [deepseek.MODELS[0]]
    assert reply["state"] == "sources_only" and not reply["claims"]
    with client("maintainer") as maint:
        path = "versions/" + vid + "/export-policy"
        rules = maint.get(path).raise_for_status().json()["rules"]
        assert len(rules) == 2
        with monkeypatch.context() as m:
            m.setenv("KF_AUDIT_OFF", "1")
            stopped = (
                maint.put(
                    path,
                    json={
                        "rules": [],
                        "expected_revision": 1,
                        "synthetic": True,
                        "request_id": "stop19",
                    },
                )
                .raise_for_status()
                .json()
            )
            assert stopped["rules"] == []
            assert (
                maint.put(
                    path,
                    json={
                        "rules": rules,
                        "expected_revision": 2,
                        "synthetic": True,
                        "request_id": "deny19",
                    },
                ).status_code
                == 503
            )
        with db() as c:
            event = c.execute(
                "SELECT * FROM emergency_audit WHERE target=%s", (vid + ":2",)
            ).fetchone()
            assert event["action"] == "revoke" and not event["replayed_at"]
        assert not maint.get(path).json()["rules"]
        reviewed_chat.approve(a, vid, [deepseek.MODELS[0]], revision=2)
        with db() as c:
            assert (
                c.execute(
                    """SELECT count(*) n FROM emergency_audit e JOIN audit_events a
              USING(event_id) WHERE a.event_id=%s AND e.occurred_at=a.created_at
              AND e.replayed_at>=e.occurred_at""",
                    (event["event_id"],),
                ).fetchone()["n"]
                == 1
            )
        assert len(sent) == 1
        fresh = reviewed_chat.ask(a, deepseek.MODELS[0])
        assert fresh["state"] == "published" and sent == [deepseek.MODELS[0]] * 2
        print("R19", reply["turn_id"], event["event_id"], fresh["turn_id"])


def test_r22_execution_failure_distinct_from_not_run(eval_api, monkeypatch):
    from knowflow.cases import runs

    qc, _ = eval_api
    dataset = qc.post(
        "/datasets", json={"request_id": "new22", "name": "R22 合成对照"}
    ).json()
    frozen = (
        qc.post(
            "/datasets/" + dataset["dataset_id"] + "/versions",
            json={
                "request_id": "freeze22",
                "cases": [
                    {
                        "question": "客户端 5.4 消息迟延要做什么？",
                        "evidence": "刷新消息订阅",
                    }
                ],
            },
        )
        .raise_for_status()
        .json()
    )

    def execute():
        return (
            qc.post(
                "/evaluations/runs",
                json={
                    "request_id": str(uuid4()),
                    "dataset_revision": frozen["dataset_revision"],
                    "experiment": "single",
                },
            )
            .raise_for_status()
            .json()
        )

    def interrupted(*args):
        raise RuntimeError("B22 injected fault")

    with monkeypatch.context() as m:
        m.setattr(runs, "_measure", interrupted)
        first = execute()
    url = "/evaluations/runs/" + first["run_id"]
    failed = qc.get(url).raise_for_status().json()
    assert failed["status"] == "failed" and failed["finished_at"]
    assert failed["summary"]["metrics"]["recall_at_5"]["value"] is None
    second = execute()
    recovered = (
        qc.get("/evaluations/runs/" + second["run_id"]).raise_for_status().json()
    )
    assert recovered["status"] == "completed" and first["run_id"] != second["run_id"]
    assert recovered["summary"]["metrics"]["answer_accuracy"]["value"] is None
    assert qc.get(url).json() == failed
    print("R22", first["run_id"], second["run_id"], failed["reason"])
