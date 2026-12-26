"""A date or a short follow-up must not turn a grade question into a hotel search."""

import pytest
import test_turns

from knowflow import agents
from knowflow.db import db

api = test_turns.api


@pytest.mark.parametrize("prefix", ["本人", "自己", "我"])
def test_identity_is_not_a_destination(prefix):
    plan = agents.plan(
        prefix + "的差旅等级是什么？", {"departure_date": "2027-05-01"}, {}
    )
    assert plan["grade"] and not plan["limit"]
    assert plan["city"] is None and plan["as_of"] == "2027-05-01"


def test_ask_grade_after_draft_does_not_extend_trip(api):
    initial = test_turns.ask(api, "下周去上海出差，住两晚，帮我起草申请。")
    assert initial["draft"]
    grade = test_turns.ask(api, "我的差旅等级呢？")
    assert [row["claim_key"] for row in grade["claims"]] == ["grade"]
    assert not grade.get("draft")
    assert not test_turns.ask(api, "那同事的差旅等级呢？")["claims"]
    with db() as c:
        rows = c.execute("SELECT turn_id FROM tool_calls WHERE status='ok'").fetchall()
        assert len(rows) == 2
        assert {r["turn_id"] for r in rows} == {grade["turn_id"], initial["turn_id"]}


def test_asking_for_grade_and_lodging_keeps_trip():
    plan = agents.plan("按本人的差旅等级查上海住宿上限", {"city": "上海"}, {})
    assert plan["limit"] and plan["city"] == "上海"
