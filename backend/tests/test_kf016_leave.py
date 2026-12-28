"""Synthetic personal balance examples, without database, model or MCP I/O."""

from datetime import date

import pytest

from knowflow import agents, planning
from knowflow.db import digest

DAY = date(2032, 4, 7)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(agents, "today", lambda: DAY)


def propose(question, balance=4, **changes):
    p = agents.plan(question, {}, {})
    data = {
        "balance": balance,
        "as_of": DAY.isoformat(),
        "unit": "天",
        "record_ref": "sample",
        **changes,
    }
    receipt = {
        "tool": "get_my_leave_balance",
        "fresh": True,
        "tool_call_id": "call",
        "receipt_ref": "sample",
        "result_digest": digest(data),
        "args_digest": digest({"leave_type": "年假", "as_of": DAY.isoformat()}),
    }
    rows, _ = agents.propose(
        p, [], {"leave": {**data, "tool_call_id": "call"}}, local_quotes=False
    )
    return p, rows, receipt


@pytest.mark.parametrize(
    "q,balance,expected",
    [
        ("我打算请五天年假，够吗？", 4, "余额不足，还差 1 天"),
        ("我能休四天年假吗？", 4, "余额足够，预计还剩 0 天"),
        ("我准备休半天年休假，余额够不够？", 1.5, "预计还剩 1.0 天"),
        ("我的年假够休两天半吗？", 1, "还差 1.5 天"),
        ("我想请 3.2 天年假，还差多少？", 2.9, "还差 0.3 天"),
        ("我想申请一天半的年假，目前够吗？", 2, "预计还剩 0.5 天"),
        ("我打算休年假３天，想知道还剩多少天？", 5, "预计还剩 2 天"),
        ("我想申请年假五天，还差多少天？", 1, "还差 4 天"),
        ("本人计划休十二天年假，余额够吗？", 0, "还差 12 天"),
        ("我请年假两天后，还剩几天？", 4, "预计还剩 2 天"),
        ("我想休年假 5 天，需提前 2 天申请，余额够吗？", 2, "还差 3 天"),
        ("我想在2032-05-06请三天年假，余额够吗？", 4, "预计还剩 1 天"),
    ],
)
def test_one_duration(q, balance, expected):
    p, [row], receipt = propose(q, balance)
    assert expected in row["text"]
    assert "审批" in row["text"]
    assert agents.review(p, row, None, receipt)


@pytest.mark.parametrize(
    "duration",
    [
        "四小时",
        "3天4小时",
        "2到4天",
        "三四天",
        "3天或5天",
        "大概四天",
        "两天加半天",
        "0天",
        "-2天",
        "3.2.1天",
        "30000天",
        "1,234天",
        "5月8日至10日的",
        "下周一到周三的",
        "明年的两天",
        "几天",
    ],
)
def test_no_implicit_conversion(duration):
    p, [row], receipt = propose(f"我计划休{duration}年假，余额够吗？")
    assert "暂无法判断" in row["text"]
    assert agents.review(p, row, None, receipt)


@pytest.mark.parametrize(
    "q",
    [
        "我打算休年假两天，需要提前几天申请？",
        "我想请四天年假，提前两天够吗？",
        "我想请年假，提前三天申请够吗？",
        "我想休两天年假，不用算余额够不够。",
        "请帮王晓红申请三天年假，余额够吗？",
        "我的年假余额能否结转？",
        "我计划休两天年假，能否审批通过？",
        "不要查我的年假余额，想休两天够吗？",
        "他想请三天年假，余额够吗？",
        "张晓青打算休5天年假，余额够不够？",
        "我同事想请年假五天，查一下余额够吗。",
    ],
)
def test_no_read(q):
    p, rows, _ = propose(q)
    assert not rows
    assert not any(s["action"] == "leave" for s in planning.local(p, [], ["tools"]))


def test_receipt_and_difference():
    p, [row], receipt = propose("我计划请六天年假，还差几天？")
    assert agents.review(p, row, None, receipt)
    changed = {**row, "text": row["text"].replace("还差 2", "还差 1")}
    assert not agents.review(p, changed, None, receipt)
    assert not agents.review(
        {**p, "question": "我想请五天年假，够吗"}, row, None, receipt
    )
    for change in ({"fresh": False}, {"args_digest": "bad"}, {"receipt_ref": "bad"}):
        assert not agents.review(p, row, None, {**receipt, **change})
    for change in ({"unit": "小时"}, {"balance": True}, {"as_of": "2032-04-06"}):
        assert not propose(p["question"], **change)[1]


def test_normal_balance():
    p, [row], receipt = propose("我的年假还剩几天？")
    assert row["text"] == "截至 2032-04-07，本人年假余额为 4 天。"
    assert agents.review(p, row, None, receipt)


def test_negated_duration_is_not_a_plan():
    _, [row], _ = propose("我不打算休五天年假，查一下我的年假余额够不够。")
    assert "暂无法判断" in row["text"]
    assert "还差" not in row["text"]
