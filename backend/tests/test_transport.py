"""A reused channel must not carry a principal across turns."""

import test_turns

from knowflow import gateway
from knowflow.db import db

api = test_turns.api


def test_worker_channel_binds_every_read(api, monkeypatch):
    monkeypatch.setenv("KF_MCP_REUSE", "1")
    a, _ = api
    with gateway.worker_transport():
        first = test_turns.ask(api, "上海住宿标准是多少？")
        assert first["state"] == "published"
        channel = gateway._worker.client
        assert a.post("auth/login", json={"user_id": "maintainer"}).is_success
        sid = a.post("sessions", json={}).json()["session_id"]
        assert test_turns.ask((a, sid), "杭州住宿标准是多少？")["state"] == "published"
        test_turns.ask((a, sid), "查同事的年假余额")
        assert gateway._worker.client is channel
        with db() as c:
            rows = c.execute(
                "SELECT * FROM tool_receipts ORDER BY created_at"
            ).fetchall()
            assert [r["subject_id"] for r in rows] == ["employee", "maintainer"]
            assert len({r["tool_call_id"] for r in rows}) == 2
            assert len({r["receipt_ref"] for r in rows}) == 2
            assert c.execute("SELECT count(*) n FROM tool_calls").fetchone()["n"] == 2
    assert not hasattr(gateway._worker, "client")
