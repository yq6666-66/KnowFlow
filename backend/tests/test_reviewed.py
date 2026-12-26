"""Synthetic end-to-end scenario. The test suite cannot contact the provider."""

import io
import json
import os
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from psycopg import sql

from knowflow import deepseek, dispatcher
from knowflow.db import db
from knowflow.knowledge import seed_document
from knowflow.main import app
from knowflow.seed import initialize


def book():
    w = Workbook()
    w.active.title = "住宿标准"
    w.active.append(["城市", "等级", "住宿上限（元/人/晚）"])
    w.active.append(["泉州", "B级", 386])
    w.create_sheet("交通标准").append(["列车", "动车二等座"])
    w.create_sheet("审批备注").append(["留在本机", "禁止发送的合成备注"])
    buf = io.BytesIO()
    w.save(buf)
    return buf.getvalue()


def prepare():
    with db() as c:
        version = seed_document(c, "travel", "住宿联调.xlsx", book(), "maintainer")
    return version["version_id"]


def approve(a, vid, models, revision=0):
    assert a.post("auth/login", json={"user_id": "maintainer"}).is_success
    path = f"versions/{vid}/export-policy"
    info = a.get(path).json()
    scope = next(i["id"] for i in info["scopes"] if i["label"] == "住宿标准")
    rules = [{"scope_id": scope, "model": m, "effect": "allow"} for m in models]
    out = a.put(
        path,
        json={
            "rules": rules,
            "expected_revision": revision,
            "synthetic": True,
            "request_id": str(uuid4()),
        },
    )
    assert out.is_success, out.text
    assert a.post("auth/login", json={"user_id": "employee"}).is_success


def ask(a, model, question="泉州住两晚最多多少钱？", fallback=False, sid=None):
    if not sid:
        sid = a.post("sessions", json={}).json()["session_id"]
    body = {
        "question": question,
        "generation_model": model,
        "reviewed_only": True,
        "allow_fallback": fallback,
        "request_id": str(uuid4()),
        "knowledge_base_ids": ["travel"],
        "trip_fields": {"purpose": "合成的内部事由"},
    }
    path = f"sessions/{sid}/messages"
    r = a.post(path, json=body)
    assert r.status_code == 202, r.text
    task = dispatcher.take()
    assert task["turn_id"] == r.json()["turn_id"]
    dispatcher.dispatch(task)
    assert a.post(path, json=body).json() == r.json()
    return a.get("turns/" + task["turn_id"]).json()


@pytest.fixture
def setup(monkeypatch, tmp_path):
    if os.getenv("KF_TEST_DB") != "1":
        pytest.skip("local postgres only")
    name = "test_reviewed_" + uuid4().hex
    schema = sql.Identifier(name)
    with db() as c:
        assert c.info.host in {"127.0.0.1", "localhost", "::1"}
        c.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
    try:
        monkeypatch.setenv("PGOPTIONS", f"-c search_path={name},public")
        monkeypatch.setenv("KF_FILES", str(tmp_path))
        monkeypatch.setenv("KF_MODELS", str(tmp_path))
        monkeypatch.setenv("KF_DEEPSEEK_ENABLED", "1")
        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-" + "0" * 32)
        monkeypatch.setenv("KF_DEEPSEEK_BUDGET_CNY", "5")
        monkeypatch.setattr(deepseek, "_post", lambda *_: pytest.fail("no network"))
        initialize()
        a = TestClient(app, base_url="http://testserver/api/v1/")
        yield a, prepare()
        a.close()
    finally:
        with db() as c:
            c.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


def mock(body, extra=""):
    data = json.loads(body["messages"][1]["content"])
    answer = {
        "generated_text": "\n".join(e["text"] for e in data["evidence"]) + extra,
        "citation_ids": [e["id"] for e in data["evidence"]],
    }
    return httpx.Response(
        200,
        json={
            "model": body["model"],
            "usage": {"prompt_tokens": 200, "completion_tokens": 35},
            "choices": [
                {"finish_reason": "stop", "message": {"content": json.dumps(answer)}}
            ],
        },
    )


@pytest.mark.parametrize("backup", [True, False])
def test_sheet_and_fallback(setup, monkeypatch, backup):
    a, vid = setup
    primary, secondary = deepseek.MODELS
    approve(a, vid, deepseek.MODELS if backup else [primary])
    calls = []

    def fake(body, key, timeout):
        raw = json.dumps(body, ensure_ascii=False)
        for word in (
            "内部事由",
            "泉州住两晚",
            "合成备注",
            "动车",
            "employee",
            "chunk_id",
            "record_ref",
        ):
            assert word not in raw
        assert 1 <= timeout <= 18
        assert "772" in raw
        calls.append(body["model"])
        if body["model"] == primary:
            return httpx.Response(429)
        return mock(body)

    monkeypatch.setattr(deepseek, "_post", fake)
    result = ask(a, primary, fallback=True)
    assert calls == ([primary, secondary] if backup else [primary]), result
    if backup:
        assert result["state"] == "published" and result["model"] == secondary
        assert "772" in result["generated_text"] and len(result["citations"]) == 2
        assert result["usage"]["cost"] is None
    else:
        assert result["state"] == "sources_only"
    with db() as c:
        assert c.execute("SELECT count(*) n FROM tool_calls").fetchone()["n"] == 1


def test_tool_only_stays_local_even_with_model_and_fallback(setup):
    a, vid = setup
    approve(a, vid, deepseek.MODELS)
    for question, key in [
        ("本人的差旅等级是什么？", "grade"),
        ("我还有多少年假余额？", "balance"),
        ("按月汇总我2026年第二季度差旅支出", "report"),
    ]:
        result = ask(a, deepseek.MODELS[0], question, fallback=True)
        assert result["state"] == "published", result
        assert [item["claim_key"] for item in result["claims"]] == [key]
        assert result["mode"] == "local_demo" and "model" not in result
        assert not result["usage"]["attempts"]


def test_no_approval_withdrawal_and_invalid_response(setup, monkeypatch):
    a, vid = setup
    primary = deepseek.MODELS[0]
    approve(a, vid, [])
    assert ask(a, primary)["state"] == "sources_only"
    approve(a, vid, [primary], 1)
    monkeypatch.setattr(
        deepseek, "_post", lambda body, key, timeout: mock(body, "可全额报销")
    )
    result = ask(a, primary, fallback=True)
    assert result["state"] == "sources_only" and len(result["usage"]["attempts"]) == 1
    approve(a, vid, [], 2)
    monkeypatch.setattr(deepseek, "_post", lambda *_: pytest.fail("revoked"))
    assert ask(a, primary)["state"] == "sources_only"


def test_config_revision_live_permits_and_timeout_signal(setup, monkeypatch):
    from knowflow.operations import window_status

    a, vid = setup
    model = deepseek.MODELS[0]
    approve(a, vid, [model])
    assert a.get("operations/health").status_code == 403
    a.post("auth/login", json={"user_id": "admin"})
    assert a.get("operations/health").json()["signal"] == "low_volume"
    assert window_status([{"finished": 20, "failed": 1}] * 2) == "alert"
    assert (
        window_status([{"finished": 20, "failed": 1}, {"finished": 19, "failed": 3}])
        == "low_volume"
    )
    assert window_status([{"finished": 50, "failed": 1}] * 2) == "observe"
    path = "prompts/business/"
    assert a.post(
        path + "versions",
        json={
            "content": "【金额优先】本地说明禁止外发",
            "request_id": str(uuid4()),
            "parent_version": 1,
        },
    ).is_success

    def activate(version, old):
        a.post("auth/login", json={"user_id": "admin"})
        assert a.post(
            path + "activate",
            json={
                "version": version,
                "request_id": str(uuid4()),
                "expected_version": old,
            },
        ).is_success
        a.post("auth/login", json={"user_id": "employee"})

    activate(2, 1)
    captured = []

    def fake(body, key, timeout):
        captured.append(body["messages"][0]["content"])
        return mock(body)

    monkeypatch.setattr(deepseek, "_post", fake)
    out = ask(a, model)
    activate(1, 2)
    trace = a.get("traces/" + out["trace_id"]).json()
    assert next(i["version"] for i in trace["prompts"] if i["role"] == "business") == 2
    assert ask(a, model)["state"] == "published"
    assert "先列出金额" in captured[0] and "本地说明" not in captured[0]
    assert "先列出金额" not in captured[1]
    with db() as c:
        c.execute("UPDATE sessions SET updated_at=now()-interval '31 days'")
    assert a.get("turns/" + out["turn_id"]).status_code == 404
    assert a.get("traces/" + out["trace_id"]).status_code == 404
    assert not a.get("sessions").json()["items"]


def test_generic_passages_and_revocation_during_call(setup, monkeypatch):
    a, _ = setup
    with db() as c:
        v = seed_document(
            c,
            "travel",
            "园区手册.md",
            "# 访客须知\n\n访客停车需要提前登记车牌。\n\n# 内部管理\n\n访客停车涉及合成内部通行码。".encode(),
            "maintainer",
        )
    a.post("auth/login", json={"user_id": "maintainer"})
    path = "versions/" + v["version_id"] + "/export-policy"
    scopes = a.get(path).json()["scopes"]
    model = deepseek.MODELS[0]
    rule = {
        "scope_id": next(s["id"] for s in scopes if "访客须知" in s["label"]),
        "model": model,
        "effect": "allow",
    }

    def grant(rev, rules):
        a.post("auth/login", json={"user_id": "maintainer"})
        assert a.put(
            path,
            json={
                "request_id": str(uuid4()),
                "expected_revision": rev,
                "rules": rules,
                "synthetic": True,
            },
        ).is_success
        a.post("auth/login", json={"user_id": "employee"})

    grant(0, [rule])

    def fake(body, key, timeout):
        assert "通行码" not in str(body)
        assert "登记车牌" in str(body)
        assert "说说" not in str(body)
        return mock(body)

    monkeypatch.setattr(deepseek, "_post", fake)
    assert ask(a, model, "说说访客停车的要求")["state"] == "published"

    def revoke(body, key, timeout):
        grant(1, [])
        return fake(body, key, timeout)

    monkeypatch.setattr(deepseek, "_post", revoke)
    with pytest.raises(dispatcher.Stop):
        ask(a, model, "说说访客停车的要求")
    with db() as c:
        assert c.execute("SELECT count(*) AS n FROM publications").fetchone()["n"] == 1
        assert (
            c.execute(
                "SELECT status FROM deepseek_attempts ORDER BY created_at DESC LIMIT 1"
            ).fetchone()["status"]
            == "access_changed"
        )


@pytest.mark.parametrize(
    "a,b,conflict",
    [
        ("访客停车时限 2 小时。", "访客停车时限 3 小时。", True),
        ("访客停车允许过夜。", "访客停车禁止过夜。", True),
        ("访客停车需登记车牌。", "访客停车无需登记车牌。", True),
        ("访客停车上限 2 小时。", "访客停车提前 3 天申请。", False),
        ("访客停车 2 小时。", "访客停车2小时", False),
    ],
)
def test_generic_conflicts(a, b, conflict):
    from knowflow.reviewed import conflicting

    assert conflicting([{"text": a}, {"text": b}]) is conflict


def test_model_budget_and_last_seconds_never_send(setup, monkeypatch):
    a, vid = setup
    flash, pro = deepseek.MODELS
    approve(a, vid, deepseek.MODELS)
    monkeypatch.setenv("KF_DEEPSEEK_BUDGET_CNY", "0.02")
    assert deepseek.status(flash)["enabled"]
    assert not deepseek.status(pro)["enabled"]
    sid = a.post("sessions", json={}).json()["session_id"]
    response = a.post(
        f"sessions/{sid}/messages",
        json={
            "request_id": str(uuid4()),
            "question": "泉州住两晚多少钱？",
            "reviewed_only": True,
            "generation_model": pro,
        },
    )
    assert response.status_code == 409
    monkeypatch.setattr(deepseek, "_request_window", lambda *_: 0.4)
    result = ask(a, flash, fallback=True)
    assert result["state"] == "sources_only"
    assert result["usage"]["attempts"] == []
    assert deepseek.status()["reserved_cny"] == 0
