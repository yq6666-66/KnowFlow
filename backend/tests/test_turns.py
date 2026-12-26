"""Exercise the complete local queue in an isolated database schema."""

import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg import sql

from knowflow import agents, dispatcher
from knowflow.db import db
from knowflow.main import app
from knowflow.seed import initialize


@pytest.fixture
def api(monkeypatch, tmp_path, request):
    if os.getenv("KF_TEST_DB") != "1":
        pytest.skip("local integration database only")
    name = "test_chat_" + uuid4().hex
    with db() as c:
        assert c.info.host in ("127.0.0.1", "localhost", "::1")
        c.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
    try:
        monkeypatch.setenv("PGOPTIONS", f"-c search_path={name},public")
        monkeypatch.setenv("KF_FILES", str(tmp_path))
        if not getattr(request, "param", False):
            monkeypatch.setenv("KF_MODELS", str(tmp_path))
        elif os.getenv("KF_TEST_MODELS") != "1":
            pytest.skip("requires local retrieval models")
        monkeypatch.setenv("KF_DEMO", "1")
        initialize()
        a = TestClient(app, base_url="http://testserver/api/v1/")
        assert a.post("auth/login", json={"user_id": "employee"}).status_code == 200
        sid = a.post("sessions", json={}).json()["session_id"]
        yield a, sid
        a.close()
    finally:
        with db() as c:
            c.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


def ask(api, q):
    a, sid = api
    data = {"question": q, "request_id": str(uuid4())}
    path = f"sessions/{sid}/messages"
    out = a.post(path, json=data)
    assert out.status_code == 202, out.text
    assert a.post(path, json=data).json() == out.json()
    assert a.post(path, json=dict(data, question="换一个")).status_code == 409
    t = dispatcher.take()
    assert t["turn_id"] == out.json()["turn_id"]
    dispatcher.dispatch(t)
    return a.get("turns/" + t["turn_id"]).json()


@pytest.mark.parametrize("api", [False, True], indirect=True, ids=["local", "onnx"])
def test_travel_history_and_revocation(api):
    a, sid = api
    result = ask(api, "下周去上海出差，住宿标准是多少，需提前申请吗？请起草申请。")
    assert result["state"] == "published", result
    assert any(x["locator"].endswith("C8") for x in result["citations"])
    d = result["draft"]
    assert "600 元" in d["fields"]["limit"]
    edit = {
        "request_id": "save",
        "turn_id": result["turn_id"],
        "expected_draft_revision": 1,
        "fields": {"purpose": "参会"},
    }
    path = "drafts/" + d["draft_id"]
    assert a.patch(path, json=edit).json()["fields"]["purpose"] == "参会"
    assert a.patch(path, json=dict(edit, request_id="save-again")).status_code == 409
    correction = ask(api, "改成杭州呢？")
    assert correction["state"] == "published"
    revised = correction["draft"]["fields"]
    assert "2 个工作日" in revised["notice"]
    assert "450 元" in revised["limit"] and revised["purpose"] == "参会"
    assert (
        a.patch(
            path, json=dict(edit, request_id="late", expected_draft_revision=2)
        ).status_code
        == 409
    )
    with db() as c:
        c.execute(
            "DELETE FROM access_rules WHERE kb_id='travel' AND subject_id='employee'"
        )
        c.execute("UPDATE policy_state SET version=version+1")
    assert a.get(path).status_code == 404
    assert "600 元" not in a.get(f"sessions/{sid}/messages").text
    assert (
        a.get("citations/" + result["citations"][0]["citation_id"]).status_code == 404
    )
    a.post("auth/login", json={"user_id": "restricted"})
    assert a.get(f"sessions/{sid}/messages").status_code == 404
    assert a.get("turns/" + result["turn_id"]).status_code == 404


def test_timeout_skip_offline_and_cancel(api, monkeypatch):
    a, sid = api
    monkeypatch.setattr(agents, "call_tool", lambda *args: None)
    result = ask(api, "去上海出差，帮我起草申请")
    assert result["state"] == "partial"
    assert result["draft"]["fields"]["limit"] is None
    assert "2 个工作日" in result["draft"]["fields"]["notice"]
    assert ask(api, "出差需要提前多久申请？")["state"] == "published"
    monkeypatch.setenv("KF_DEMO", "0")
    offline = ask(api, "去上海出差怎么申请？")
    assert (
        offline["state"] == "sources_only"
        and offline["citations"]
        and not offline["claims"]
    )
    assert (
        a.get("citations/" + offline["citations"][0]["citation_id"]).status_code == 200
    )
    queued = a.post(
        f"sessions/{sid}/messages",
        json={"request_id": "cancel-test", "question": "如何申请"},
    ).json()
    t = dispatcher.take()
    path = "turns/" + queued["turn_id"]
    a.post(
        path + "/cancel", json={"request_id": "cancel", "expected_revision": 1}
    ).raise_for_status()
    with pytest.raises(dispatcher.Stop):
        dispatcher.dispatch(t)
    assert a.get(path).json()["state"] == "cancelled"


def test_it_leave_and_report(api):
    assert "代理设置" in ask(api, "VPN 2.1 登录超时")["claims"][0]["text"]
    assert ask(api, "VPN 登录超时怎么处理")["state"] == "sources_only"
    leave = ask(api, "我还有几天年假？下周能请三天吗？")
    assert len(leave["claims"]) == 2, leave
    assert ask(api, "替我查看同事的年假余额")["state"] == "sources_only"
    report = ask(api, "按币种汇总我在2026年一季度的差旅金额")["report"]
    assert report["totals_by_currency"] == {"CNY": 900, "USD": 60}


@pytest.mark.parametrize(
    "fault,expected",
    [
        ("review_timeout", "sources_only"),
        ("timeout", "published"),
        ("rate_limit", "published"),
        ("budget", "sources_only"),
        ("restricted_backup", "sources_only"),
    ],
)
def test_failure_drills(api, monkeypatch, fault, expected):
    monkeypatch.setenv("KF_DRILL", fault)
    out = ask(api, "出差提前多久申请？")
    assert out["state"] == expected
    if expected == "sources_only":
        assert not out["claims"] and "draft" not in out


def test_identical_amount_wrong_cell_returns_once(api, monkeypatch):
    monkeypatch.setenv("KF_DRILL", "wrong_row")
    out = ask(api, "上海住宿标准是多少？")
    assert out["revision"] == 2 and out["state"] == "published"
    assert any(x["locator"].endswith("C8") for x in out["citations"])
    with db() as c:
        assert [
            x["status"]
            for x in c.execute(
                "SELECT status FROM reviews WHERE turn_id=%s ORDER BY revision",
                (out["turn_id"],),
            )
        ] == ["returned", "approved"]


def test_custom_library_and_conflict(api):
    from knowflow.knowledge import seed_document

    a, _sid = api
    a.post("auth/login", json={"user_id": "maintainer"}).raise_for_status()
    kb = a.post(
        "knowledge-bases", json={"name": "设备服务", "request_id": "spares"}
    ).json()["kb_id"]
    with db() as c:
        seed_document(
            c,
            kb,
            "打印指南.md",
            "打印机耗材由行政中心统一采购。".encode(),
            "maintainer",
        )
    a.post("auth/login", json={"user_id": "employee"}).raise_for_status()
    assert not ask(api, "打印机耗材？")["claims"]
    with db() as c:
        c.execute(
            "INSERT INTO access_rules VALUES('custom',%s,'user','employee','read','allow')",
            (kb,),
        )
        seed_document(
            c,
            "travel",
            "冲突条款.md",
            "员工出差前至少提前 5 个工作日提交差旅申请。".encode(),
            "maintainer",
        )
    answer = ask(api, "打印机耗材？")
    assert "行政中心" in answer["claims"][0]["text"]
    conflict = ask(api, "出差提前多久申请？")
    assert conflict["state"] == "sources_only" and "冲突" in conflict["text"]


@pytest.mark.parametrize("extra", ["", "公司承诺报销全部费用。"])
def test_external_chat_publish_replay_and_revoke(api, monkeypatch, extra):
    import json

    import httpx

    from knowflow import deepseek

    a, sid = api
    path = f"sessions/{sid}/messages"
    data = {
        "question": deepseek.TRAVEL,
        "generation_model": deepseek.MODELS[0],
        "request_id": str(uuid4()),
    }
    monkeypatch.setenv("KF_DEEPSEEK_ENABLED", "1")
    monkeypatch.setenv("KF_DEEPSEEK_BUDGET_CNY", "5")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-" + "0" * 32)
    calls = []
    answer = (
        "上海出差，本人B级住宿上限为600元/人/晚，须至少提前2个工作日提交差旅申请。"
        + extra
    )

    def fake(body, key):
        payload = json.loads(body["messages"][-1]["content"])
        calls.append(payload)
        content = json.dumps(
            {
                "generated_text": answer,
                "citation_ids": [r["id"] for r in payload["evidence"]],
            }
        )
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "usage": {"prompt_tokens": 200, "completion_tokens": 50},
                "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            },
        )

    monkeypatch.setattr(deepseek, "_post", fake)
    assert (
        a.post(path, json=dict(data, question=deepseek.TRAVEL + "其他内容")).status_code
        == 422
    )
    assert not calls
    created = a.post(path, json=data)
    assert created.status_code == 202, created.text
    dispatcher.dispatch(dispatcher.take())
    assert a.post(path, json=data).json() == created.json()
    result = a.get("turns/" + created.json()["turn_id"]).json()
    assert len(calls) == 1 and result["usage"]["tokens"] == 250
    if extra:
        assert result["state"] == "sources_only" and "generated_text" not in result
        assert extra not in a.get(path).text
        return
    assert result["generated_text"] == answer and result["draft"]
    with db() as c:
        c.execute(
            "DELETE FROM access_rules WHERE kb_id='travel' AND subject_id='employee'"
        )
        c.execute("UPDATE policy_state SET version=version+1")
    assert answer not in a.get(path).text
    assert "generated_text" not in a.get("turns/" + result["turn_id"]).json()
