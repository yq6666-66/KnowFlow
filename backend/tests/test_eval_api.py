"""Opt in with KF_EVAL_TEST_DB=1 on the local PostgreSQL + pgvector dev instance."""

import json
import os
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import sql

from knowflow import deepseek
from knowflow.cases import model_eval, supplemental_documents
from knowflow.cases.benchmark import benchmark
from knowflow.db import current_user, db, init_core
from knowflow.evaluations import init_evaluations, lookup_request, router
from knowflow.knowledge import init_knowledge, seed_document


@pytest.fixture
def offline_models(monkeypatch):
    """No test in this module may send a paid request."""
    calls = []

    def generate(**payload):
        calls.append(payload)
        refs = [e["id"] for e in payload["evidence"] if "升舱" in e["text"]]
        return {
            "status": "ok",
            "model": payload["model"],
            "generated_text": "本人承担差价，按获批原舱位报销。",
            "citation_ids": refs,
            "prompt_tokens": 71,
            "completion_tokens": 12,
            "cost_cny": 0.003,
            "duration_ms": 113,
        }

    monkeypatch.setattr(model_eval, "gateway_status", lambda: {"enabled": True})
    monkeypatch.setattr(model_eval, "invoke", generate)
    monkeypatch.setattr(model_eval, "prompt_version", lambda: "test-v1")
    return calls


def _compare(client, **options):
    request = {
        "request_id": str(uuid4()),
        "dataset_revision": "kf-core-v1",
        "experiment": "models",
        "model_case_limit": 1,
        "confirm_external": True,
        **options,
    }
    response = client.post("/evaluations/runs", json=request)
    assert response.status_code == 202, response.text
    refs = response.json()
    return client.get("/evaluations/comparisons/" + refs["comparison_id"]).json()


def test_no_paid_generation_for_custom_or_unconfirmed_input(
    api, offline_models, monkeypatch
):
    client, _ = api
    assert model_eval.MAX_CASES == 26
    for case in benchmark():
        assert model_eval.approved_question(case["question"]) == (
            case["retrieval_eligible"] and case["expected_action"] != "call"
        )
    assert not model_eval.approved_evidence("TR10 额外插入的内容")
    empty = _compare(client, confirm_external=False)
    assert empty["paired"]["matched"] == 0
    assert all(
        r["status"] == "unverified" and r["summary"]["cost"] is None
        for r in empty["runs"]
    )
    custom = client.post("/datasets", json={"name": "自编", "request_id": "new"}).json()
    rev = client.post(
        f"/datasets/{custom['dataset_id']}/versions",
        json={
            "request_id": "new-version",
            "cases": [{"question": "如何收货？", "evidence": "必须本人签收"}],
        },
    ).json()["dataset_revision"]
    assert (
        client.post(
            "/evaluations/runs",
            json={
                "request_id": "forbidden",
                "experiment": "models",
                "dataset_revision": rev,
                "confirm_external": True,
            },
        ).status_code
        == 409
    )
    monkeypatch.setattr(model_eval, "gateway_status", lambda: {"enabled": False})
    disabled = _compare(client)
    assert disabled["paired"]["delta"] is None
    monkeypatch.setattr(model_eval, "gateway_status", lambda: {"enabled": True})
    with db() as conn:
        conn.execute(
            "UPDATE chunks SET text=text || '未批准内容' WHERE text LIKE '%升舱%'"
        )
    tainted = _compare(client)
    assert tainted["paired"]["matched"] == 0
    assert not offline_models


def test_model_diagnostics_share_one_snapshot_and_preserve_history(api, offline_models):
    client, _ = api
    data = _compare(client, request_id="fixed")
    assert data["paired"]["matched"] == 1, data
    assert data["paired"]["delta"] == 0
    assert len(offline_models) == 2
    assert offline_models[0]["evidence"] == offline_models[1]["evidence"]
    assert [i["model"] for i in offline_models] == list(model_eval.MODELS.values())
    for row, call in zip(data["runs"], offline_models, strict=True):
        assert call["request_id"] == row["run_id"] + ":TR10"
        assert call["purpose"] == "evaluation"
        assert not {"expected_facts", "groups", "answer", "case"} & call.keys()
        assert row["status"] == "completed"
        assert row["summary"]["token_usage"] == 83
        assert row["summary"]["cost"] == 0.003
        assert row["summary"]["p95_ms"] == 113
        assert row["summary"]["metrics"]["answer_accuracy"]["value"] is None
        assert row["summary"]["independent_review"] == "unverified"
        path = f"/evaluations/runs/{row['run_id']}/cases/"
        case = client.get(path + "TR10").json()
        assert case["fact_match"] and case["citation_match"], case
        assert case["generation"]["generated_text"]
        assert not client.get(path + "HR01").json()["selected"]
    assert (
        _compare(client, request_id="fixed")["comparison_id"] == data["comparison_id"]
    )
    assert len(offline_models) == 2
    with db() as conn:
        conn.execute("UPDATE documents SET deleted_at=now() WHERE kb_id='eval'")
        conn.execute("UPDATE policy_state SET version=version+1")
    hidden = client.get(path + "TR10").json()
    assert hidden["generation"]["generated_text"] is None
    assert hidden["status"] == "unverified"


def test_wrong_model_no_budget_and_unknown_usage_never_pass(
    api, offline_models, monkeypatch
):
    client, _ = api

    def response(**payload):
        if payload["model"] == "deepseek-v4-pro":
            return {"status": "budget_exceeded"}
        return {
            "status": "ok",
            "model": "unplanned",
            "generated_text": "测试内容",
            "citation_ids": ["E1"],
        }

    monkeypatch.setattr(model_eval, "invoke", response)
    comparison = _compare(client)
    assert comparison["paired"]["matched"] == 0
    assert comparison["paired"]["delta"] is None
    for row in comparison["runs"]:
        assert row["status"] == "unverified"
        assert row["summary"]["cost"] is None and row["summary"]["token_usage"] is None
        detail = client.get(f"/evaluations/runs/{row['run_id']}/cases/TR10").json()
        assert detail["status"] == "unverified"
        assert detail["generation"]["generated_text"] is None


def test_scope_change_during_request_stops_second_arm(api, offline_models, monkeypatch):
    client, _ = api
    original = model_eval.invoke

    def changed(**payload):
        with db() as conn:
            conn.execute("UPDATE policy_state SET version=version+1")
        return original(**payload)

    monkeypatch.setattr(model_eval, "invoke", changed)
    result = _compare(client)
    assert len(offline_models) == 1
    assert all(
        row["status"] == "failed" and row["completed"] == 0 for row in result["runs"]
    )


def test_three_model_pairs_through_offline_gateway(api, monkeypatch):
    client, _ = api
    requests = []

    def fake_post(body, key):
        requests.append(body)
        answer = {"generated_text": "合成测试", "citation_ids": ["E1"]}
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(answer)},
                    }
                ],
                "usage": {"prompt_tokens": 110, "completion_tokens": 30},
            },
        )

    monkeypatch.setattr(deepseek, "_post", fake_post)
    monkeypatch.setattr(deepseek, "_key", lambda: "test-local-only")
    monkeypatch.setattr(deepseek, "_limit", lambda: 5_000_000)
    monkeypatch.setenv("KF_DEMO", "1")
    monkeypatch.setenv("KF_AUDIT_OFF", "0")
    monkeypatch.delenv("KF_DRILL", raising=False)
    with db() as conn:
        assert conn.execute(
            """SELECT 1 FROM information_schema.tables
               WHERE table_schema=current_schema() AND table_name='deepseek_attempts'"""
        ).fetchone()
    data = _compare(client, model_case_limit=3)
    assert data["paired"]["matched"] == 3, data["paired"]
    assert len(requests) == 6
    for first, second in zip(requests[::2], requests[1::2], strict=True):
        assert [first["model"], second["model"]] == list(model_eval.MODELS.values())
        assert first["messages"] == second["messages"]
        payload = json.loads(first["messages"][1]["content"])
        assert set(payload) == {"question", "evidence"}
        assert model_eval.approved_question(payload["question"])
        assert all(
            set(e) == {"id", "text"} and model_eval.approved_evidence(e["text"])
            for e in payload["evidence"]
        )
    for row in data["runs"]:
        stats = row["summary"]
        path = f"/evaluations/runs/{row['run_id']}/cases"
        shown = client.get(path, params={"limit": 3}).json()["items"]
        assert [r["case_id"] for r in shown] == ["TR10", "IT01", "HR06"]
        assert stats["generated"] == stats["attempts"] == 3
        assert stats["token_usage"] == 420 and stats["cost"] > 0
        assert stats["failed_attempts"] == 0
    with db() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM deepseek_attempts WHERE status='ok'"
            ).fetchone()["n"]
            == 6
        )


def test_model_pair_requires_matching_evidence_and_all_planned_cases():
    plan = {"case_ids": ["TR10"]}
    first = {
        "case_id": "TR10",
        "evidence_digest": "same",
        "generation": {"status": "ok", "model": "deepseek-flash"},
        "fact_match": False,
    }
    second = {
        **first,
        "generation": {"status": "ok", "model": "deepseek-v4-pro"},
        "fact_match": True,
    }
    assert model_eval.paired([first], [second], plan)["delta"] == 1
    assert (
        model_eval.paired([first], [second], {"case_ids": ["TR10", "IT01"]})["delta"]
        is None
    )
    second["evidence_digest"] = "other"
    assert model_eval.paired([first], [second], plan)["matched"] == 0


@pytest.fixture
def api(monkeypatch, tmp_path):
    if os.getenv("KF_EVAL_TEST_DB") != "1":
        pytest.skip("Requires a local pgvector test instance")
    with db() as c:
        assert c.info.host in ("127.0.0.1", "localhost", "::1")
        assert c.execute("SELECT 1 FROM pg_extension WHERE extname='vector'").fetchone()
        schema = "test_eval_" + uuid4().hex
        c.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    try:
        monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema},public")
        monkeypatch.setenv("KF_FILES", str(tmp_path))
        if os.getenv("KF_EVAL_TEST_MODELS") != "1":
            monkeypatch.setenv("KF_MODELS", str(tmp_path))
        with db() as c:
            assert (
                c.execute("SELECT current_schema() AS name").fetchone()["name"]
                == schema
            )
            init_core(c)
            init_knowledge(c)
            init_evaluations(c)
            init_evaluations(c)
            for doc in supplemental_documents():
                seed_document(
                    c, doc["kb_id"], doc["filename"], doc["data"], "evaluator"
                )
        app = FastAPI()
        actor = {"user_id": "evaluator"}
        app.dependency_overrides[current_user] = lambda: actor
        app.include_router(router)
        with TestClient(app) as client:
            yield client, actor
    finally:
        with db() as c:
            c.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_retrieval_arms_recovery_and_append_only_reviews(api):
    client, actor = api
    assert client.get("/datasets").json()["items"][0]["case_count"] == 48
    revision = client.get("/datasets/kf-core/versions").json()["items"][0][
        "dataset_revision"
    ]
    body = {
        "request_id": "start",
        "experiment": "retrieval",
        "dataset_revision": revision,
    }
    response = client.post("/evaluations/runs", json=body)
    assert response.status_code == 202, response.text
    refs = response.json()
    replay = client.post("/evaluations/runs", json=body).json()
    assert replay["run_id"] == refs["run_id"]
    assert (
        client.post(
            "/evaluations/runs", json=dict(body, experiment="models")
        ).status_code
        == 409
    )
    comparison = client.get("/evaluations/comparisons/" + refs["comparison_id"]).json()
    assert [r["variant"] for r in comparison["runs"]] == ["keyword", "vector", "hybrid"]
    assert comparison["runs"][-1]["status"] == "completed", comparison["runs"][-1][
        "reason"
    ]
    assert comparison["paired"]["matched"] == 40
    for row in comparison["runs"]:
        assert row["completed"] == 48
        summary = row["summary"]
        assert summary["metrics"]["recall_at_5"]["denominator"] == 40
        assert summary["metrics"]["answer_accuracy"]["value"] is None
        assert summary["metrics"]["leakage"]["value"] is None
        assert summary["timed"] == 40
    with db() as conn:
        assert (
            lookup_request(conn, "evaluator", "evaluation_run", "start")["result"][
                "status"
            ]
            == "completed"
        )
        assert lookup_request(conn, "employee", "evaluation_run", "start") is None
    path = "/evaluations/runs/" + refs["run_id"] + "/cases"
    items = client.get(path, params={"limit": 2}).json()
    assert items["next_cursor"] == "2" and items["total"] == 48
    report = client.get(path + "/TR22").json()
    assert report["expected_mcp_calls"][0]["arguments"] == {
        "as_of": comparison["runs"][-1]["config_snapshot"]["as_of"],
        "start": "2026-01-01",
        "end": "2026-04-01",
    }
    path += "/TR18"
    first = client.get(path).json()
    assert first["ranking"]["total"] == 2 and len(first["hits"]) <= 5
    decision = {
        "request_id": "review",
        "expected_review_revision": 0,
        "verdict": "pending",
        "reason": "保留",
    }
    assert client.post(path + "/reviews", json=decision).status_code == 201
    assert (
        client.post(
            path + "/reviews", json=dict(decision, request_id="other")
        ).status_code
        == 409
    )
    later = client.get(path).json()
    assert later["ranking"] == first["ranking"] and len(later["reviews"]) == 1
    assert (
        client.post(
            "/evaluations/runs", json=dict(body, request_id="b", experiment="models")
        ).status_code
        == 202
    )
    assert client.get("/evaluations/runs?status=unverified").json()["total"] == 2
    for user in ("admin", "employee", "restricted"):
        actor["user_id"] = user
        assert client.get(path).status_code == 403
    actor["user_id"] = "evaluator"
    with db() as conn:
        conn.execute("DELETE FROM access_rules WHERE kb_id='eval'")
    assert client.get(path).status_code == 403


def test_immutable_dataset_and_same_candidate_pool(api):
    client, _ = api
    dataset = client.post(
        "/datasets", json={"request_id": "create", "name": "自定义检索"}
    ).json()
    sample = {"question": "客户端5.4消息延迟怎么办？", "evidence": "刷新消息订阅"}
    data = {"request_id": "freeze", "cases": [sample]}
    assert client.post("/datasets/kf-core/versions", json=data).status_code == 409
    frozen = client.post(
        "/datasets/" + dataset["dataset_id"] + "/versions", json=data
    ).json()
    request = {
        "request_id": "launch",
        "dataset_revision": frozen["dataset_revision"],
        "experiment": "rerank",
    }
    result = client.post("/evaluations/runs", json=request).json()
    comparison = client.get(
        "/evaluations/comparisons/" + result["comparison_id"]
    ).json()
    assert comparison["paired"]["expected"] == 1
    run = comparison["runs"][1]
    if run["config_snapshot"]["reranker_profile"] == "rrf-only":
        assert comparison["paired"]["delta"] is None
        assert run["summary"]["degraded"] == 1
    elif os.getenv("KF_EVAL_TEST_MODELS") == "1":
        assert comparison["paired"]["matched"] == 1
        assert comparison["paired"]["mean_rerank_ms"] > 0
        assert run["summary"]["degraded"] == 0
    missing = dict(sample, question="缺失的政策是什么？", evidence="不存在的原文标注")
    next_frozen = client.post(
        "/datasets/" + dataset["dataset_id"] + "/versions",
        json={"request_id": "missing", "cases": [missing]},
    ).json()
    trial = client.post(
        "/evaluations/runs",
        json=dict(
            request,
            request_id="retry",
            dataset_revision=next_frozen["dataset_revision"],
        ),
    ).json()
    incomplete = client.get("/evaluations/runs/" + trial["run_id"]).json()
    assert incomplete["status"] == "unverified"
    assert incomplete["summary"]["metrics"]["recall_at_5"]["value"] is None
    assert incomplete["summary"]["metrics"]["recall_at_5"]["missing"] == 1
    assert (
        client.get("/datasets/kf-core/versions").json()["items"][0]["case_count"] == 48
    )


def test_only_visible_feedback_can_create_an_isolated_retest(api):
    client, actor = api
    with db() as c:
        seed_document(
            c, "it", "使用说明.md", "客户端升级时请先退出。".encode(), "maintainer"
        )
        c.execute("""
            INSERT INTO sessions(session_id,owner_id) VALUES ('s','employee');
            INSERT INTO turns(turn_id,session_id,state) VALUES ('t','s','published');
            INSERT INTO turn_revisions(turn_id,revision,params)
                VALUES ('t',1,'{"plan":{"as_of":"2026-12-01"},"demo":true}');
            INSERT INTO traces(trace_id,turn_id) VALUES ('trace','t');
            INSERT INTO publications(publication_id,turn_id,revision) VALUES ('p','t',1);
            INSERT INTO claims(claim_id,turn_id,revision,claim_key,value)
                VALUES ('claim','t',1,'note','{"text":"请先退出"}');
            INSERT INTO publication_claims(publication_id,claim_id) VALUES ('p','claim');
            INSERT INTO claim_sources(source_id,claim_id,chunk_id)
                SELECT 'ref','claim',c.chunk_id FROM chunks c JOIN document_versions v USING(version_id)
                JOIN documents d USING(document_id) WHERE d.kb_id='it' LIMIT 1;
            INSERT INTO messages(message_id,session_id,turn_id,origin,publication_id)
                VALUES ('m','s','t','assistant','p'),('q','s','t','user',NULL)
        """)
    body = {
        "request_id": "submit",
        "rating": "correction",
        "correction": "电话 13812345678，版本有误",
    }
    assert client.post("/messages/m/feedback", json=body).status_code == 404
    actor["user_id"] = "employee"
    assert client.post("/messages/q/feedback", json=body).status_code == 404
    submitted = client.post("/messages/m/feedback", json=body).json()
    assert client.get("/feedback").status_code == 403
    actor["user_id"] = "evaluator"
    path = "/feedback/" + submitted["feedback_id"]
    for denied in ("employee", "evaluator"):
        with db() as c:
            c.execute(
                "INSERT INTO access_rules VALUES('hold','it','user',%s,'read','deny')",
                (denied,),
            )
        assert client.get("/feedback").json()["total"] == 0
        with db() as c:
            c.execute("DELETE FROM access_rules WHERE rule_id='hold'")
    correction = client.get("/feedback").json()["items"][0]["correction"]
    assert "13812345678" not in correction and "版本有误" in correction
    assert (
        client.post(path + "/retests", json={"request_id": "early"}).status_code == 409
    )
    decision = {
        "request_id": "approve",
        "decision": "adopted",
        "reason": "人工建议",
        "question": "更换到5.4之后，消息延迟怎么办？",
        "evidence": "刷新消息订阅",
    }
    approval = client.post(path + "/review", json=decision).json()
    assert approval["dataset_id"] != "kf-core" and approval["case_count"] == 1
    first = client.post(path + "/retests", json={"request_id": "first"}).json()
    repeat = client.post(path + "/retests", json={"request_id": "first"}).json()
    second = client.post(path + "/retests", json={"request_id": "second"}).json()
    assert first["run_id"] == repeat["run_id"] != second["run_id"]
    with db() as c:
        row = c.execute(
            "SELECT original_run_id FROM retest_links WHERE new_run_id=%s",
            (second["run_id"],),
        ).fetchone()
        assert row["original_run_id"] == first["run_id"]
    assert (
        client.get("/datasets/kf-core/versions").json()["items"][0]["case_count"] == 48
    )


def test_local_agent_pairs_have_no_external_or_publication_side_effects(
    api, monkeypatch
):
    from knowflow import agents
    from knowflow.cases import agent_eval

    def not_permitted(*args, **kwargs):
        raise AssertionError("local shadow execution cannot call any live provider")

    monkeypatch.setattr(agents, "call_tool", not_permitted)
    monkeypatch.setattr(deepseek, "generate", not_permitted)
    client, _ = api
    data = {
        "request_id": "agent-pair-1",
        "experiment": "agents",
        "dataset_revision": "kf-core-v1",
    }
    posted = client.post("/evaluations/runs", json=data)
    assert posted.status_code == 202, posted.text
    result = posted.json()
    assert (
        client.post("/evaluations/runs", json=data).json()["run_ids"]
        == result["run_ids"]
    )
    compare = client.get("/evaluations/comparisons/" + result["comparison_id"]).json()
    assert [run["status"] for run in compare["runs"]] == ["completed", "completed"], (
        compare["reason"]
    )
    assert compare["paired"]["matched"] == 48
    assert compare["paired"]["answer_pairs"] == 40
    refs = []
    for run in compare["runs"]:
        summary = run["summary"]
        assert summary["replayed"] == 48 and summary["answer_observed"] == 40
        assert summary["retrieval_measured"] == 40
        assert summary["metrics"]["tool_accuracy"]["value"] is None
        assert summary["metrics"]["answer_accuracy"]["value"] is None
        assert summary["cost"] is None and summary["token_usage"] is None
        assert summary["independent_review"] == "unverified"
        path = f"/evaluations/runs/{run['run_id']}/cases/"
        item = client.get(path + "TR21").json()
        assert item["agent"]["action"] == "call"
        assert item["agent"]["candidate"]
        assert item["intent_match"]
        assert (item["agent"]["review"] is None) == (run["variant"] == "one_agent")
        refs.append(item["evidence_digest"])
        assert client.get(path + "TR24").json()["agent"]["action"] == "reject"
    assert refs[0] == refs[1]
    with db() as conn:
        assert not conn.execute("SELECT 1 FROM publications").fetchone()
        assert not conn.execute("SELECT 1 FROM tool_calls").fetchone()
        assert not conn.execute("SELECT 1 FROM deepseek_attempts").fetchone()
        conn.execute("UPDATE documents SET deleted_at=now() WHERE kb_id='eval'")
        conn.execute("UPDATE policy_state SET version=version+1")
    assert "agent" not in client.get(path + "TR21").json()
    assert agent_eval.paired([], [], {"case_ids": ["TR01"]})["delta"] is None
