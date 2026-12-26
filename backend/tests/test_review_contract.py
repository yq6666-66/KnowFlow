"""Object retention in an active synthetic chat, with no provider calls."""

import test_turns
from test_turns import ask

from knowflow.db import db

api = test_turns.api


def test_report_expires_even_in_active_history(api):
    client, sid = api
    result = ask(api, "按币种汇总我在2026年一季度的差旅金额")
    report = "reports/" + result["report"]["report_id"]
    receipt = "citations/" + result["citations"][0]["citation_id"]
    assert client.get(report).json()["totals_by_currency"]["CNY"] == 900
    assert client.get(receipt).is_success
    with db() as c:
        c.execute(
            "UPDATE messages SET created_at=now()-interval '30 days' WHERE turn_id=%s",
            (result["turn_id"],),
        )
    current = ask(api, "出差申请要提前多久？")
    assert current["claims"]
    assert client.get(report).status_code == 404
    assert client.get(receipt).status_code == 404
    expired = client.get("turns/" + result["turn_id"]).json()
    assert expired["visibility"] == "hidden"
    assert not expired["claims"] and not expired["citations"]
    history = client.get(f"sessions/{sid}/messages")
    assert history.is_success and current["message_id"] in history.text
    assert "totals_by_currency" not in history.text and "900 CNY" not in history.text


def test_old_draft_does_not_reappear_in_a_followup(api):
    client, sid = api
    original = ask(api, "下周去上海出差，请起草申请。")
    path = "drafts/" + original["draft"]["draft_id"]
    edit = {
        "request_id": "edit",
        "turn_id": original["turn_id"],
        "expected_draft_revision": 1,
        "fields": {"purpose": "合成内部会议"},
    }
    assert client.patch(path, json=edit).is_success
    with db() as c:
        c.execute(
            "UPDATE drafts SET edited_at=now()-interval '31 days' WHERE draft_id=%s",
            (original["draft"]["draft_id"],),
        )
    assert client.get(path).status_code == 404
    assert client.patch(path, json=edit).status_code == 404
    same = client.get("turns/" + original["turn_id"]).json()
    assert same["claims"] and "draft" not in same
    fresh = ask(api, "改去杭州出差，也请起草申请。")
    assert fresh["draft"]["fields"]["purpose"] is None
    history = client.get(f"sessions/{sid}/messages")
    assert history.is_success and fresh["draft"]["draft_id"] in history.text
    assert "合成内部会议" not in history.text


def test_edited_draft_has_its_own_clock_but_summary_expires(api):
    client, _ = api
    original = ask(api, "下周去上海出差，请起草申请。")
    path = "drafts/" + original["draft"]["draft_id"]
    with db() as c:
        c.execute(
            "UPDATE messages SET created_at=now()-interval '31 days' WHERE turn_id=%s",
            (original["turn_id"],),
        )
    assert client.get(path).is_success
    assert "draft" not in ask(api, "改成杭州呢？")
