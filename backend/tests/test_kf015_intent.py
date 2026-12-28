"""New local development examples. No provider, database or MCP process."""

from contextlib import nullcontext
from datetime import date

import pytest

from knowflow import agents, planning

DAY = "2031-02-09"
PERMS = ("tools", "report")
TABLE = {
    "kb_id": "travel",
    "filename": "会展试算.xlsx",
    "locator": "场馆!A7:D7",
    "requires_review": False,
    "chunk_id": "demo-7",
    "text": "A3=地点 | B3=任务 | C3=级别 | D3=住宿费标准(元/人/晚)\n"
    "A7=星屿馆 | B7=展台布置 | C7=D | D7=389",
}
CITY = {
    **TABLE,
    "locator": "市区!A7:C7",
    "text": "A3=城市 | B3=等级 | C3=住宿费标准(元/人/晚)\nA7=滁州 | B7=D | C7=309",
}


@pytest.fixture
def dispatch(monkeypatch):
    monkeypatch.setattr(agents, "today", lambda: date.fromisoformat(DAY))
    monkeypatch.setattr(agents, "db", nullcontext)

    def run(q, hits=(), perms=PERMS, memory=None, fields=None):
        calls = []

        def spy(turn, task, name, request):
            calls.append((name, request))
            return {"tool_call_id": f"dev-{len(calls)}"}

        monkeypatch.setattr(agents, "call_tool", spy)
        monkeypatch.setattr(agents, "account", lambda *_: {"permissions": perms})
        p = agents.plan(q, fields or {}, memory or {})
        steps = planning.local(p, hits, perms)
        turn = {
            "owner_id": "demo",
            "turn_id": "dev",
            "scope_revision": 5,
            "_actions": [step["action"] for step in steps],
        }
        agents.execute(turn, "task", p, hits)
        # A second dispatch cannot turn a denied or irrelevant goal into a
        # read even if the suggested action list includes all three tools.
        count = len(calls)
        turn["_actions"] = ["grade", "leave", "report", "grade"]
        agents.execute(turn, "task", p, hits)
        assert len(calls) == count
        assert len(dict(calls)) == count
        return p, {s["goal"]: s["action"] for s in steps}, dict(calls)

    return run


@pytest.mark.parametrize(
    "q",
    [
        "那我出差属于哪一档？",
        "先核对我的差旅档位。",
        "查一下本人当前职级。",
    ],
)
def test_explicit_grade_keeps_the_date_but_not_the_draft(dispatch, q):
    p, goals, calls = dispatch(
        q,
        [CITY],
        fields={"departure_date": "2031-03-15"},
        memory={"city": "滁州", "nights": 4, "draft": True},
    )
    assert goals == {"grade": "grade"} and not p["branches"]
    assert not (p["draft"] or p["city"] or p["nights"])
    assert calls == {"get_my_travel_grade": {"as_of": "2031-03-15"}}


def test_compound_read_preserves_independent_dates_and_grouping(dispatch):
    p, goals, calls = dispatch(
        "先核对我的差旅档位，再查一下自己的年休假结余，顺便按月统计我上一个季度的差旅开支。",
        fields={"departure_date": "2031-03-07"},
    )
    assert not p["other"] and not p["branches"]
    assert goals == {"grade": "grade", "balance": "leave", "report": "report"}
    assert calls == {
        "get_my_travel_grade": {"as_of": "2031-03-07"},
        "get_my_leave_balance": {"as_of": DAY, "leave_type": "年假"},
        "summarize_travel": {
            "as_of": "2031-03-07",
            "start": "2030-10-01",
            "end": "2031-01-01",
            "group_by": "month",
        },
    }


@pytest.mark.parametrize(
    "q",
    [
        "那出差审批一般需要几天呢？",
        "我去滁州住四晚，只想知道出差申请最迟提前几天提交。",
        "我在滁州的住宿申请需要提前多久？",
        "我可以在哪查看本人的年休假余额？",
        "年假剩余天数怎么算？",
        "我的差旅等级怎么认定？",
        "我上季度的差旅费有哪些报销规定？",
        "我上季度的差旅支出统计有什么权限要求？",
        "请给出员工差旅等级示例。",
        "滁州住宿需要哪些发票？",
        "我的年假余额是否可转赠？",
        "2030年末的差旅报表怎么填？我能看模板吗？",
        "2030Q3差旅支出统计口径是什么？",
        "我还有几天病假？",
        "不要帮我查年休假结余。",
        "请别替我去汇总我上季度的差旅支出。",
        "我上季度差旅开销需要哪些材料？",
        "出差档位有哪几种？",
        "我的年休假结余可以保留到明年吗？",
        "滁州D级住宿费标准是多少？",
        "只查A级差旅等级的酒店上限。",
        "滁州出差只看制度，不查我的差旅等级，住宿上限是多少？",
    ],
)
def test_policy_and_unrelated_questions_never_read_records(dispatch, q):
    p, goals, calls = dispatch(
        q, [CITY], memory={"city": "滁州", "nights": 4, "draft": True}
    )
    assert not calls and not p["other"]
    assert not set(goals.values()) & {"grade", "leave", "report"}


@pytest.mark.parametrize(
    "subject",
    [
        "查一下许菁的年休假余额",
        "请告诉我王晨的年休假结余",
        "请提供李安的差旅等级",
        "王晨的年休假余额是多少",
        "代查全组的年假结余",
        "汇总团队上季度差旅开支",
        "把我的年假余额发送到群里",
    ],
)
def test_refuse_all_private_reads_preserve_public_policy(dispatch, subject):
    policy = {
        "kb_id": "travel",
        "requires_review": False,
        "chunk_id": "demo-rule",
        "text": "出差申请应至少提前7个工作日提交。",
    }
    q = f"出差需要提前几天申请？{subject}。也查我的出差级别。"
    p, goals, calls = dispatch(q, [policy])
    assert not calls and goals["grade"] == "deny"
    assert p["other"] and p["branches"] and goals["notice"] == "read"
    claims, missing = agents.propose(p, [policy], {})
    assert [c["key"] for c in claims] == ["notice"]
    assert any("他人" in reason for reason in missing)


def test_general_document_question_survives_denied_report(dispatch):
    p, goals, calls = dispatch("实验室防潮有哪些操作要求？再统计同事去年的差旅支出。")
    assert goals["report"] == "deny" and p["branches"] and not calls


def test_report_permission_is_independent(dispatch):
    q = "汇总我2030Q3的差旅支出，再查本人年休假还剩几天。"
    _, goals, calls = dispatch(q, perms=("tools",))
    assert goals == {"balance": "leave", "report": "deny"}
    assert list(calls) == ["get_my_leave_balance"]
    assert not dispatch(q, perms=("report",))[2]
    assert dispatch(q)[2]["summarize_travel"] == {
        "as_of": DAY,
        "start": "2030-07-01",
        "end": "2030-10-01",
    }


@pytest.mark.parametrize("period", ["", "去年三季度和四季度", "上季度及本季度"])
def test_ambiguous_interval_never_becomes_a_ledger_read(dispatch, period):
    _, goals, calls = dispatch(f"我{period}的差旅支出总额有多少？")
    assert not calls and goals == {"report": "clarify"}


def test_no_city_retrieves_scoped_prices_but_cannot_guess_applicability(dispatch):
    q = "我负责展台布置，场地是星屿馆，按我的等级住两晚，上限多少？"
    p, goals, calls = dispatch(q, [TABLE])
    assert p["branches"] and p["city"] is None
    assert goals == {"limit": "grade"}
    assert calls == {"get_my_travel_grade": {"as_of": DAY}}
    for hit in (
        CITY,
        {**TABLE, "kb_id": "eval"},
        {**TABLE, "requires_review": True},
        {**TABLE, "text": TABLE["text"].replace("展台布置", "灯具运输")},
    ):
        _, goals, calls = dispatch(q, [hit])
        assert goals == {"limit": "clarify"} and not calls
    assert not planning.options(p, planning.local(p, [TABLE], PERMS), [TABLE])


def test_explicit_and_implicit_grade_requests_are_distinct(dispatch):
    q = "按本人的等级查滁州住宿上限"
    p, goals, calls = dispatch(q)
    assert p["city"] == "滁州" and goals == {"limit": "clarify"} and not calls
    assert list(dispatch(q, [CITY])[2]) == ["get_my_travel_grade"]
    _, goals, calls = dispatch("请查我的职级。滁州住宿上限是多少？", [CITY])
    assert goals == {"grade": "grade", "limit": "grade"}
    assert list(calls) == ["get_my_travel_grade"]
