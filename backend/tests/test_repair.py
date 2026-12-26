"""Only failed fields can be replaced on the second pass."""

import test_turns

from knowflow import agents, generation
from knowflow.db import db

api = test_turns.api


def test_same_price_repairs_only_rejected_field(api, monkeypatch):
    monkeypatch.setenv("KF_DRILL", "wrong_row")
    calls, drafts = [], []
    read = agents.execute
    propose = generation.generate

    def observe_read(*args):
        calls.append(True)
        return read(*args)

    def observe_draft(*args):
        rows, pending = propose(*args)
        drafts.append({r["key"] for r in rows})
        return rows, pending

    monkeypatch.setattr(agents, "execute", observe_read)
    monkeypatch.setattr(generation, "generate", observe_draft)
    answer = test_turns.ask(api, "下周去上海出差，住宿标准是多少？需要提前申请吗？")
    assert answer["state"] == "published"
    assert drafts == [{"limit", "notice"}, {"limit"}]
    assert len(calls) == 1
    assert {row["claim_key"] for row in answer["claims"]} == drafts[0]
    trace = api[0].get("traces/" + answer["trace_id"]).json()
    assert trace["plans"][-1]["decision"]["repair"] == ["limit"]
    with db() as c:
        assert c.execute("SELECT count(*) n FROM tool_calls").fetchone()["n"] == 1
        assert c.execute("SELECT count(*) n FROM tool_receipts").fetchone()["n"] == 1
