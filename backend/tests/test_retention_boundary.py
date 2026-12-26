"""KF-010 / KF-007 boundary checks in disposable, local test_chat schemas."""

import json
from contextlib import closing, suppress
from uuid import uuid4

import httpx
import pytest
import test_turns
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_retention import document, login, remove
from test_turns import ask

from knowflow import business, deepseek, dispatcher, gateway, knowledge
from knowflow.db import db
from knowflow.main import app

api = test_turns.api


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    monkeypatch.setenv("KF_DEEPSEEK_ENABLED", "0")
    monkeypatch.setenv("KF_AUDIT_OFF", "0")
    monkeypatch.delenv("KF_DRILL", raising=False)


def client(actor):
    browser = TestClient(app, base_url="http://testserver/api/v1/")
    login(browser, actor)
    return closing(browser)  # Avoid starting the app lifespan and its worker threads.


def plan(admin, subject, *, kind="department", action="read", effect="remove"):
    return (
        admin.post(
            "access/previews",
            json={
                "request_id": str(uuid4()),
                "kb_id": "travel",
                "subject_type": kind,
                "subject_id": subject,
                "action": action,
                "effect": effect,
            },
        )
        .raise_for_status()
        .json()
    )


def change(admin, p, ref):
    return admin.post(
        "access/changes",
        json={
            "request_id": ref,
            "scope_revision": p["scope_revision"],
            "preview_id": p["preview_id"],
        },
    )


def test_r18_t02_cleanup_retry_receipt_after_revoke(api, tmp_path):
    """Losing delete while retaining manage must cover lookup as well as direct routes."""
    maint, _ = api
    login(maint, "maintainer")
    doc = document()
    key = tmp_path / doc["storage_key"]
    original = key.read_bytes()
    job_id = remove(maint, doc["document_id"])
    path = "jobs/" + job_id
    key.write_bytes(b"synthetic mismatch")
    with db() as c:
        assert knowledge.cleanup_one(c)
    old = maint.get(path).raise_for_status().json()
    assert old["can_retry"]
    key.write_bytes(original)
    data = {
        "request_id": "retry-once",
        "expected_attempt": old["attempt"],
        "expected_revision": old["revision"],
    }
    url = "requests/retry-once?operation=job_retry"
    assert (
        maint.post(path + "/retry", json=data).raise_for_status().json()["attempt"] == 2
    )
    assert maint.get(url).raise_for_status().json()["result"]["job_id"] == job_id
    with client("admin") as admin:
        planned = plan(admin, "maintainer", action="delete")
        assert change(admin, planned, "lose-delete").status_code == 200
    assert maint.get("knowledge-bases/travel/jobs").status_code == 200
    assert maint.get(path).status_code == 404
    assert maint.post(path + "/retry", json=data).status_code == 404
    assert maint.get(url).status_code == 404
    with db() as c:
        assert knowledge.cleanup_one(c)
        assert not knowledge.cleanup_one(c)
        assert c.execute(
            "SELECT attempt,local_status FROM document_cleanups WHERE cleanup_id=%s",
            (job_id,),
        ).fetchone() == {"attempt": 2, "local_status": "cleared"}
    assert not key.exists() and maint.get(url).status_code == 404


def test_r19_t13_audit_loss_after_queue_before_tool(api, monkeypatch):
    browser, sid = api
    out = (
        browser.post(
            f"sessions/{sid}/messages",
            json={
                "question": "我还有几天年假？下周能请三天吗？",
                "request_id": "before-audit",
            },
        )
        .raise_for_status()
        .json()
    )
    turn = dispatcher.take()
    assert turn["turn_id"] == out["turn_id"]
    attempts = []

    def observe(call, name, args):
        attempts.append(name)
        raise RuntimeError("isolated mock, no MCP traffic")

    monkeypatch.setattr(gateway, "_invoke_bound", observe)
    monkeypatch.setenv("KF_AUDIT_OFF", "1")
    with suppress(dispatcher.Stop):
        try:
            dispatcher.dispatch(turn)
        except HTTPException as exc:
            assert exc.status_code == 503
    with db() as c:
        assert not c.execute(
            "SELECT 1 FROM publications WHERE turn_id=%s", (out["turn_id"],)
        ).fetchone()
        assert not c.execute(
            "SELECT 1 FROM tool_receipts JOIN tool_calls USING(tool_call_id) WHERE turn_id=%s",
            (out["turn_id"],),
        ).fetchone()
    assert attempts == []


def test_r18_r20_t02_t14_membership_change_hides_old_sources_and_draft(
    api, monkeypatch
):
    employee, sid = api
    monkeypatch.setattr(
        gateway,
        "_invoke_bound",
        lambda call, name, args: business.run(name, args, call=call),
    )
    result = ask(api, "下周去上海出差，住宿标准是多少，需提前申请吗？请起草申请。")
    path = "turns/" + result["turn_id"]
    citations = ["citations/" + x["citation_id"] for x in result["citations"]]
    sources = [
        "versions/" + x["version_id"] + "/preview"
        for x in result["citations"]
        if x["kind"] == "document"
    ]
    draft = "drafts/" + result["draft"]["draft_id"]
    history = f"sessions/{sid}/messages"
    trace = "traces/" + result["trace_id"]
    assert len(sources) == 2 and len(citations) > 2
    assert "600 元" in employee.get(draft).raise_for_status().text
    assert all(employee.get(url).status_code == 200 for url in sources + citations)
    before_trace = employee.get(trace).raise_for_status().json()
    assert set(before_trace) == {
        "turn_id",
        "trace_id",
        "duration_ms",
        "status",
        "spans",
        "plans",
        "prompts",
        "usage",
    }
    assert before_trace["spans"] and before_trace["plans"]
    with (
        client("admin") as admin,
        client("restricted") as denied,
        client("evaluator") as direct,
    ):
        stale = plan(admin, "employee")
        assert (stale["before"], stale["after"]) == (1, 0)
        with db() as c:
            # Simulate a membership import through the application's policy revision fence.
            c.execute("UPDATE policy_state SET version=version+1")
            c.execute("""INSERT INTO memberships(user_id,department_id) VALUES
                    ('restricted','employee'),('evaluator','employee')""")
            c.execute("""UPDATE memberships SET valid_to=now() WHERE user_id='evaluator'
                         AND department_id='evaluator'""")
            c.execute("""INSERT INTO access_rules VALUES
                ('keep','travel','user','evaluator','read','allow'),
                ('deny','travel','user','restricted','read','deny')""")
        assert change(admin, stale, "stale").status_code == 409
        for url in sources:
            assert employee.get(url).status_code == direct.get(url).status_code == 200
            assert denied.get(url).status_code == 404
        fresh = plan(admin, "employee")
        assert fresh["scope_revision"] == stale["scope_revision"] + 1
        assert (fresh["before"], fresh["after"], fresh["affected_users"]) == (2, 1, 1)
        receipt = change(admin, fresh, "revoke-dept").raise_for_status().json()
        assert receipt["scope_revision"] == fresh["scope_revision"] + 1
        assert (
            admin.get("requests/revoke-dept?operation=access_change")
            .raise_for_status()
            .json()["result"]
            == receipt
        )
        assert admin.get("access/changes/" + receipt["change_id"]).json() == receipt
        for url in sources:
            assert employee.get(url).status_code == denied.get(url).status_code == 404
            assert direct.get(url).status_code == 200
        assert all(employee.get(url).status_code == 404 for url in citations + [draft])
        hidden = employee.get(path).raise_for_status().json()
        assert (
            hidden["visibility"] == "hidden"
            and not hidden["claims"]
            and not hidden["citations"]
        )
        assert "draft" not in hidden and "generated_text" not in hidden
        old = employee.get(history).raise_for_status().text
        assert "600 元" not in old and "2 个工作日" not in old
        assert (
            direct.get(trace).status_code == 404
        )  # Trace permission but a different owner.
        assert denied.get(trace).status_code == admin.get(trace).status_code == 403
        assert employee.get(trace).raise_for_status().json() == before_trace
        assert not any(
            marker in str(before_trace)
            for marker in ("600 元", "2 个工作日", "上海", "B 级", "C8")
        )
        for mode in ("keyword", "vector", "hybrid"):
            query = {
                "knowledge_base_ids": ["travel"],
                "query": "出差住宿标准",
                "mode": mode,
            }
            assert (
                not employee.post("search", json=query)
                .raise_for_status()
                .json()["items"]
            )
            assert direct.post("search", json=query).raise_for_status().json()["items"]
        # The next turn cannot reuse a hidden trip's city or draft.
        queued = (
            employee.post(
                history, json={"request_id": "next-turn", "question": "改成下周二呢？"}
            )
            .raise_for_status()
            .json()
        )
        with db() as c:
            row = c.execute(
                "SELECT params FROM turn_revisions WHERE turn_id=%s",
                (queued["turn_id"],),
            ).fetchone()
            assert "上海" not in str(row["params"]) and "600 元" not in str(
                row["params"]
            )


def test_r19_t13_single_outage_six_actions_and_fresh_recovery(api, monkeypatch):
    employee, sid = api
    messages = f"sessions/{sid}/messages"
    models = []
    tools = []
    summary = "客户端3.0登录超时，历史工单的处理方法为校准系统时间。"

    def fake_model(body, key, *args):
        models.append(body["model"])
        content = json.dumps({"generated_text": summary, "citation_ids": ["E1"]})
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "usage": {"prompt_tokens": 50, "completion_tokens": 15},
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            },
        )

    def fake_tool(call, name, args):
        tools.append(name)
        return business.run(name, args, call=call)

    # In-memory stand-ins at each transport boundary. No real credential, budget or network.
    monkeypatch.setattr(deepseek, "_post", fake_model)
    monkeypatch.setattr(deepseek, "_key", lambda: "in-process-only")
    monkeypatch.setattr(deepseek, "_limit", lambda: 1_000_000)
    monkeypatch.setattr(gateway, "_invoke_bound", fake_tool)

    def ticket(model, label):
        return employee.post(
            messages,
            json={
                "question": deepseek.TICKET,
                "generation_model": model,
                "request_id": label + model,
            },
        )

    def activate(admin, ref):
        return admin.post(
            "prompts/review/activate",
            json={"request_id": ref, "expected_version": 1, "version": 2},
        )

    def active(admin):
        return [
            x["version"]
            for x in admin.get("prompts/review/versions")
            .raise_for_status()
            .json()["items"]
            if x["active"]
        ]

    with (
        client("admin") as admin,
        client("maintainer") as maint,
        client("restricted") as restricted,
    ):
        admin.post(
            "prompts/review/versions",
            json={
                "request_id": "candidate",
                "parent_version": 1,
                "content": "合成测试审核版本",
            },
        ).raise_for_status()
        cleanup = remove(maint, document()["document_id"])
        upload = (
            maint.post(
                "knowledge-bases/travel/documents",
                data={"request_id": "upload"},
                files={
                    "file": ("mock.md", "合成边界测试E42".encode(), "text/markdown")
                },
            )
            .raise_for_status()
            .json()
        )
        with db() as c:
            assert knowledge.process_one(c, upload["job_id"])
        job = maint.get("jobs/" + upload["job_id"]).raise_for_status().json()
        assert job["status"] == "ready_for_publish"
        version = "versions/" + upload["version_id"]
        args = {
            "expected_revision": job["revision"],
            "expected_attempt": job["attempt"],
        }
        grant = plan(admin, "restricted", kind="user", effect="allow")
        revoke = plan(admin, "evaluator")
        query = {
            "query": "出差申请",
            "mode": "keyword",
            "knowledge_base_ids": ["travel"],
        }
        assert not restricted.post("search", json=query).json()["items"]

        monkeypatch.setenv("KF_AUDIT_OFF", "1")
        assert change(admin, grant, "blocked-grant").status_code == 503
        download = maint.get(version + "/download")
        assert (
            download.status_code == 503
            and "content-disposition" not in download.headers
        )
        assert "E42" not in download.text
        for model in deepseek.MODELS:
            assert ticket(model, "blocked-").status_code == 409
        assert (
            employee.post(
                messages,
                json={"question": "查询本人年假余额", "request_id": "blocked-tool"},
            ).status_code
            == 503
        )
        assert activate(admin, "blocked-config").status_code == 503 and active(
            admin
        ) == [1]
        assert (
            maint.post(
                version + "/publish", json=dict(args, request_id="blocked-publish")
            ).status_code
            == 503
        )
        assert not models and not tools
        assert employee.post("search", json=query).raise_for_status().json()["items"]
        assert not restricted.post("search", json=query).json()["items"]
        assert (
            maint.get("jobs/" + upload["job_id"]).json()["revision"] == job["revision"]
        )
        with db() as c:
            assert (
                c.execute("SELECT version FROM policy_state WHERE id=1").fetchone()[
                    "version"
                ]
                == grant["scope_revision"]
            )
            assert not c.execute(
                "SELECT 1 FROM operation_requests WHERE request_id LIKE 'blocked-%'"
            ).fetchone()
            assert not c.execute(
                "SELECT 1 FROM document_versions WHERE version_id=%s AND published_at IS NOT NULL",
                (upload["version_id"],),
            ).fetchone()
            for stmt in (
                "SELECT 1 FROM deepseek_attempts",
                "SELECT 1 FROM tool_calls",
                "SELECT 1 FROM turns",
                "SELECT 1 FROM publications",
            ):
                assert not c.execute(stmt).fetchone()
            assert knowledge.cleanup_one(c)
        assert maint.get("jobs/" + cleanup).json()["local_status"] == "cleared"
        emergency = change(admin, revoke, "emergency").raise_for_status().json()
        assert change(admin, revoke, "emergency").json() == emergency
        monkeypatch.setenv("KF_AUDIT_OFF", "0")
        assert not models and not tools and dispatcher.take() is None
        assert (
            active(admin) == [1]
            and not restricted.post("search", json=query).json()["items"]
        )
        assert (
            maint.get(version + "/download").raise_for_status().content
            == "合成边界测试E42".encode()
        )
        assert activate(admin, "fresh-config").status_code == 200 and active(admin) == [
            2
        ]
        assert (
            maint.post(
                version + "/publish", json=dict(args, request_id="fresh-publish")
            ).status_code
            == 200
        )
        fresh = plan(admin, "restricted", kind="user", effect="allow")
        assert change(admin, fresh, "fresh-grant").status_code == 200
        assert restricted.post("search", json=query).raise_for_status().json()["items"]
        assert ask(api, "我还有几天年假？下周能请三天吗？")["state"] == "published"
        assert tools == ["get_my_leave_balance"]
        for model in deepseek.MODELS:
            issued = ticket(model, "fresh-").raise_for_status().json()
            task = dispatcher.take()
            assert task["turn_id"] == issued["turn_id"]
            dispatcher.dispatch(task)
            assert (
                employee.get("turns/" + task["turn_id"])
                .raise_for_status()
                .json()["generated_text"]
                == summary
            )
        assert models == list(deepseek.MODELS)
        assert change(admin, revoke, "emergency").json() == emergency
        with db() as c:
            for action, target in (
                ("revoke", emergency["change_id"]),
                ("cleanup", cleanup),
            ):
                assert (
                    c.execute(
                        "SELECT count(*) n FROM audit_events WHERE action=%s AND target=%s",
                        (action, target),
                    ).fetchone()["n"]
                    == 1
                )
            assert not c.execute(
                "SELECT 1 FROM operation_requests WHERE request_id LIKE 'blocked-%'"
            ).fetchone()
