"""New development samples. All calls use local services and synthetic records."""

from copy import deepcopy
from io import BytesIO

import pytest
import test_turns
from openpyxl import Workbook

from knowflow import agents, business, deepseek, gateway, generation, reviewed
from knowflow.db import ACCOUNTS, db, digest
from knowflow.knowledge import seed_document

api = test_turns.api
TRIP = "我去镜岭出差住两晚，进行采样复测，请起草申请。"
PRIVATE = "我的差旅等级是什么？我还剩几天年假？按月汇总本人2026年第一季度的差旅支出。"


@pytest.fixture
def local(api, monkeypatch):
    monkeypatch.setenv("KF_DEEPSEEK_ENABLED", "0")
    monkeypatch.setattr(deepseek, "_post", lambda *_: pytest.fail("unexpected network"))
    monkeypatch.setattr(
        gateway,
        "_invoke_bound",
        lambda call, name, args: business.run(name, args, call=call),
    )
    return api


def _seed():
    book = Workbook()
    book.active.title = "独立样表"
    book.active.append(["地点", "任务", "级别", "住宿上限（元/人/晚）"])
    for level in ("A级", "B级"):
        book.active.append(["镜岭", "采样复测", level, "314.25"])
    stream = BytesIO()
    book.save(stream)
    with db() as c:
        seed_document(c, "travel", "测试住宿标准.xlsx", stream.getvalue(), "maintainer")


def _sources(out, key):
    ids = next(c["citation_ids"] for c in out["claims"] if c["claim_key"] == key)
    refs = {r["citation_id"]: r for r in out["citations"]}
    return [refs[i] for i in ids]


def test_local_limit_checks_both_originals_and_never_exports():
    p = agents.plan(TRIP, {}, {})
    row = {
        "text": "A1=地点 | B1=任务 | C1=级别 | D1=住宿上限（元/人/晚）\n"
        "A3=镜岭 | B3=采样复测 | C3=B级 | D3=314.25",
        "chunk_id": "record",
        "kb_id": "travel",
        "filename": "独立样表.xlsx",
        "locator": "独立样表!A3:D3",
        "requires_review": False,
    }
    proof = {
        "as_of": p["as_of"],
        "valid_from": "2020-01-02",
        "valid_to": None,
        "record_ref": "receipt",
        "grade": "B",
    }
    receipt = {
        "tool": "get_my_travel_grade",
        "receipt_ref": "receipt",
        "tool_call_id": "call",
        "fresh": True,
        "args_digest": digest({"as_of": p["as_of"]}),
        "result_digest": digest(proof),
    }
    claims, _ = agents.propose(p, [row], {"grade": {**proof, "tool_call_id": "call"}})
    (item,) = claims
    assert "628.50 元" in item["text"]
    assert agents.review(p, item, row, receipt)
    assert reviewed.local_only(p, item, [row])
    assert not agents.review(p, item, None, receipt)
    assert not agents.review(p, item, row, None)
    assert not agents.review({**p, "other": True}, item, row, receipt)
    for key, bad in (
        ("text", item["text"].replace("628.50", "628.51")),
        ("tool", "replacement"),
        ("proof", {**proof, "grade": "A"}),
        ("chunk", "neighbour"),
        ("report", {"record_count": 100}),
    ):
        assert not agents.review(p, {**item, key: bad}, row, receipt)
    for key in receipt:
        assert not agents.review(p, item, row, {**receipt, key: "wrong"})
    wrong_level = {**row, "text": row["text"].replace("B级", "A级")}
    assert not agents.review(p, item, wrong_level, receipt)


def test_dual_citation_and_partial_visibility(local):
    _seed()
    browser, sid = local
    out = test_turns.ask(local, TRIP)
    doc, tool = _sources(out, "limit")
    assert doc["locator"] == "独立样表!A3:D3"
    assert "C3=B级" in doc["text"] and "D3=314.25" in doc["text"]
    assert tool["kind"] == "tool" and "B 级" in tool["text"]
    assert "628.50 元" in out["draft"]["fields"]["limit"]
    paths = ["citations/" + item["citation_id"] for item in (doc, tool)]
    assert [browser.get(url).raise_for_status().json() for url in paths] == [doc, tool]
    with db() as c:
        value = c.execute(
            "SELECT value FROM claims WHERE claim_key='limit'"
        ).fetchone()["value"]
        assert "proof" not in value and "record_ref" not in str(value)
        assert value["tool"] not in str(out)
        c.execute(
            "DELETE FROM claim_sources WHERE source_id=%s", (tool["citation_id"],)
        )
    current = browser.get("turns/" + out["turn_id"]).raise_for_status().json()
    assert [c["claim_key"] for c in current["claims"]] == ["notice"]
    assert current["draft"]["fields"]["limit"] is None
    assert all(browser.get(url).status_code == 404 for url in paths)
    for path in (f"sessions/{sid}/messages", "drafts/" + out["draft"]["draft_id"]):
        body = browser.get(path).raise_for_status().text
        assert "628.50" not in body and "314.25" not in body and "B 级" not in body


def test_private_claims_authenticate_exact_response_on_read(local, monkeypatch):
    browser, sid = local
    out = test_turns.ask(local, PRIVATE)
    (grade,) = _sources(out, "grade")
    (balance,) = _sources(out, "balance")
    (report,) = _sources(out, "report")
    assert "B 级" in grade["text"] and "3 天" in balance["text"]
    assert "审批" not in str(out["claims"])
    assert "2026-01-01 至 2026-04-01" in report["text"]
    assert "900 CNY" in report["text"] and "2026-03 60 USD" in report["text"]
    url = "reports/" + out["report"]["report_id"]
    assert browser.get(url).raise_for_status().json() == out["report"]
    # A short tool lease controls new execution, not the approved history snapshot.
    with db() as c:
        c.execute("UPDATE tool_calls SET expires_at=now()-interval '1 second'")
    assert browser.get(url).is_success
    with db() as c:
        c.execute(
            "UPDATE tool_receipts SET result_digest='changed' WHERE tool='get_my_travel_grade'"
        )
        c.execute(
            "UPDATE claims SET value=jsonb_set(value,'{text}','\"错值 88 天\"') WHERE claim_key='balance'"
        )
    current = browser.get("turns/" + out["turn_id"]).raise_for_status().json()
    assert [c["claim_key"] for c in current["claims"]] == ["report"]
    assert current["citations"] == [report]
    monkeypatch.setitem(
        ACCOUNTS, "employee", (*ACCOUNTS["employee"][:2], ["chat", "tools"])
    )
    for src in (grade, balance, report):
        assert browser.get("citations/" + src["citation_id"]).status_code == 404
    assert browser.get(url).status_code == 404
    history = browser.get(f"sessions/{sid}/messages").raise_for_status().text
    assert not any(x in history for x in ("88 天", "3 天", "B 级", "900 CNY", "60 USD"))


def test_tampered_values_never_reach_publication_after_repair(local, monkeypatch):
    original = generation.generate

    def corrupt(*args):
        claims, pending = original(*args)
        for item in claims:
            if item["key"] == "grade":
                item["text"] = "本人差旅等级为 A 级。"
            if item["key"] == "balance":
                item["proof"]["balance"] = 88
                item["text"] = item["text"].replace("3 天", "88 天")
            if item["key"] == "report":
                item["report"] = deepcopy(item["report"])
                item["report"]["groups"][0]["amount"] += 1
        return claims, pending

    monkeypatch.setattr(generation, "generate", corrupt)
    result = test_turns.ask(local, PRIVATE)
    assert result["revision"] == 2 and result["state"] == "sources_only"
    assert not result["claims"] and not result["citations"] and "report" not in result
    with db() as c:
        assert c.execute("SELECT count(*) n FROM tool_calls").fetchone()["n"] == 3
        assert not c.execute("SELECT 1 FROM publications").fetchone()
