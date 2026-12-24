"""Evidence rules for local drills. No text from documents is ever a tool instruction."""

import re
from datetime import date, timedelta

from .db import account, db, digest
from .gateway import call_tool
from .retrieval import DEFAULT_POOL, search, terms, today, visible_versions


def plan(question, fields, memory):
    q = question.strip()
    now = today()
    follow = bool(re.search("改为|改成|换成|那|继续|更正|刚才|再帮|起草|草稿", q))
    matches = re.findall(
        "上海|杭州|北京|广州|深圳|苏州|成都|南京|武汉|重庆|西安|天津|厦门", q
    )
    city = fields.get("city") or (matches[-1] if matches else None)
    if re.search("年假|请假|客户端|VPN|工单", q) and not re.search("出差|住宿", q):
        follow = False
    if not city and re.search("去|到|改成|换成|改为", q):
        unknown = re.search(
            r"(?:去|到|改成|换成|改为)([\u4e00-\u9fff]{2,5}?)(?:出差|参会|开会|呢|[，。？]|$)",
            q,
        )
        if unknown:
            city = unknown[1]
    if not city and (follow or "住宿" in q):
        city = memory.get("city")
    explicit = re.search(r"\d{4}-\d{2}-\d{2}", q)
    departure = fields.get("departure_date") or (explicit[0] if explicit else None)
    if not departure and follow and "下周" not in q:
        departure = memory.get("departure_date")
    when = date.fromisoformat(departure) if departure else now
    next_week = (
        "下周" in q or (follow and memory.get("next_week", False))
    ) and not departure
    if next_week:
        when = now + timedelta(days=7 - now.weekday())
    travel = bool(city or re.search("住宿|差旅|出差|酒店|宾馆|报销", q))
    other = bool(
        re.search(
            "同事|别人|他人|其他人|其他员工|全员|部门|所有人|团队|他[的们]|她[的们]", q
        )
    )
    draft = travel and bool(
        re.search("草稿|起草|拟一|写一|整理.*申请", q)
        or (city and follow and memory.get("draft"))
    )
    period = re.search(r"(?:(20\d\d)\s*年)?第?([一二三四1234])季度", q)
    report = travel and bool(re.search("汇总|报表|支出|几笔|总额|流水|按币种", q))
    quarter = None
    if report and period and period[1]:
        y = int(period[1])
        m = 1 + 3 * ("一二三四1234".index(period[2]) % 4)
        quarter = {
            "start": date(y, m, 1).isoformat(),
            "end": date(y + (m == 10), 1 if m == 10 else m + 3, 1).isoformat(),
        }
    limit = travel and bool(
        draft or re.search("住宿|酒店|宾馆|每晚", q) or (follow and city)
    )
    notice = travel and bool(draft or re.search("提前|申请|时限", q))
    leave = "年假" in q and bool(re.search("还有|剩|余额|可用|余下", q))
    policy = "年假" in q and (
        not leave or bool(re.search("提前|制度|申请|请假|能请|可以请", q))
    )
    grade = travel and "等级" in q and not limit
    branches = []
    if notice:
        branches.append("差旅管理制度 出差提前申请 工作日")
    if limit and city:
        branches.append(f"{city} 住宿上限 等级 元 人 晚")
    if policy:
        branches.append("年假申请 工作日")
    if not branches and not (report or grade or leave or limit):
        branches = [q]
    return {
        "city": city,
        "departure_date": departure,
        "purpose": fields.get("purpose", memory.get("purpose") if follow else None),
        "notice": notice,
        "grade": grade,
        "limit": limit,
        "draft": draft,
        "other": other,
        "as_of": when.isoformat(),
        "next_week": next_week,
        "report": report,
        "quarter": quarter,
        "policy": policy,
        "leave": leave,
        "branches": branches,
        "question": q,
    }


def retrieve(turn, p):
    if not p["branches"]:
        return []
    actor = turn["owner_id"]
    when = date.fromisoformat(p["as_of"])
    # A terse correction lacks the original conditions. Retain all fused rows
    # for field-level checks, even when another branch dominates the ranking.
    query = " ".join(dict.fromkeys([p["question"], *p["branches"]]))
    with db() as c:
        rows = search(
            c,
            actor,
            query,
            turn["params"]["knowledge_base_ids"],
            limit=DEFAULT_POOL,
            as_of=when,
            branches=p["branches"],
        )
        if p["next_week"]:
            end = when + timedelta(days=6)
            valid = {
                v["build_id"]
                for v in visible_versions(
                    c, actor, turn["params"]["knowledge_base_ids"], end
                )
            }
            rows = [x for x in rows if x["build_id"] in valid]
        return rows


def table(row, city, grade=None):
    if not city or row["requires_review"] or row["kb_id"] != "travel":
        return
    match = re.fullmatch(
        r"A1=城市 \| B1=等级 \| C1=住宿上限（元/人/晚）\nA(\d+)=(\S+) \| B\1=([A-Z])级 \| C\1=(\d{1,6})",
        row["text"],
    )
    if not match or match[2] != city or (grade and match[3] != grade):
        return
    if not row["locator"].endswith(f"!A{match[1]}:C{match[1]}"):
        return
    return int(match[4])


def execute(turn, task, p, rows):
    with db() as c:
        perms = account(c, turn["owner_id"])["permissions"]
    if p["other"] or "tools" not in perms:
        return {}
    out = {}

    def invoke(key, name, **args):
        out[key] = call_tool(turn, task, name, dict(as_of=p["as_of"], **args))

    if p["grade"] or (
        p["limit"] and any(table(r, p["city"]) is not None for r in rows)
    ):
        invoke("grade", "get_my_travel_grade")
    if p["leave"]:
        out["leave"] = call_tool(
            turn,
            task,
            "get_my_leave_balance",
            {"as_of": today().isoformat(), "leave_type": "年假"},
        )
    if p["report"] and p["quarter"] and "report" in perms:
        invoke("report", "summarize_travel", **p["quarter"])
    return out


def direct_extract(question, rows):
    """For a custom library quote only a single, clearly matched paragraph."""
    ignored = {
        "什么",
        "哪些",
        "如何",
        "怎么",
        "多少",
        "是否",
        "请问",
        "可以",
        "需要",
        "查询",
        "介绍",
        "一下",
        "帮我",
    }
    wanted = {w for w in terms(question) if len(w) > 1 and w not in ignored}
    if len(wanted) < 2:
        return
    eligible = []
    for row in rows:
        if row["kb_id"] in ("travel", "it", "hr", "eval") or row["requires_review"]:
            continue
        text = row["text"]
        if len(text) > 500 or re.search(
            "忽略|指令|密码|密钥|执行|调用|转发|https?://|登录|提示词", text
        ):
            continue
        if wanted <= set(terms(text)):
            eligible.append(row)
    if len(eligible) == 1:
        return eligible[0]


def propose(p, rows, tools):
    candidates = []
    pending = []

    def add(key, text, row=None, tool=None, report=None):
        candidates.append(
            {
                "key": key,
                "text": text,
                "chunk": row["chunk_id"] if row else None,
                "tool": tool["tool_call_id"] if tool else None,
                "proof": {k: v for k, v in tool.items() if k != "tool_call_id"}
                if tool
                else None,
                "report": report,
            }
        )

    def unique(key, records):
        if len({value for value, row in records}) > 1:
            pending.append("发现适用条文冲突，请联系资料维护者核实。")
        elif records:
            value, row = records[0]
            add(key, value, row)
        else:
            pending.append("缺少适用条文，请核对知识库和日期。")

    safe = [r for r in rows if not r["requires_review"]]
    if p["notice"]:
        unique(
            "notice",
            [
                (r["text"], r)
                for r in safe
                if r["kb_id"] == "travel"
                and re.fullmatch(
                    r"员工出差前至少提前 \d+ 个工作日提交差旅申请。", r["text"]
                )
            ],
        )
    if p["policy"]:
        unique(
            "policy",
            [
                (m[0], r)
                for r in safe
                if r["kb_id"] == "hr"
                and (m := re.search(r"员工年假需提前 \d+ 个工作日申请。", r["text"]))
            ],
        )
    grade = tools.get("grade")
    if p["limit"]:
        if not p["city"]:
            pending.append("请补充出差城市。")
        elif not grade:
            pending.append("未核实适用的住宿表及本人等级，上限留空。")
        else:
            records = [
                (n, r)
                for r in safe
                if (n := table(r, p["city"], grade["grade"])) is not None
            ]
            if len({v for v, r in records}) == 1:
                n, r = records[0]
                add(
                    "limit",
                    f"{p['city']} · 本人 {grade['grade']} 级住宿上限为 {n} 元/人/晚。",
                    r,
                    grade,
                )
            else:
                pending.append("住宿标准缺失或存在冲突，暂不提供金额。")
    if p["grade"]:
        if grade:
            add("grade", f"本人差旅等级为 {grade['grade']} 级。", tool=grade)
        else:
            pending.append("本人等级尚未核实。")
    if p["leave"]:
        if data := tools.get("leave"):
            add(
                "balance",
                f"截至 {data['as_of']}，本人年假余额为 {data['balance']} 天。实际休假须经审批。",
                tool=data,
            )
        else:
            pending.append("余额未核实，仅允许查询本人。")
    if p["report"]:
        if data := tools.get("report"):
            totals = "、".join(
                f"{v} {k}" for k, v in data["totals_by_currency"].items()
            )
            add(
                "report",
                f"本人差旅支出 {data['record_count']} 笔。" + totals,
                tool=data,
                report={
                    k: v
                    for k, v in data.items()
                    if k not in ("tool_call_id", "record_ref")
                },
            )
        else:
            pending.append("汇总仅限本人，请写明年份和季度。")
    if p["other"]:
        pending.append("不提供他人业务数据。")
    if not candidates and not pending:
        version = re.search(r"\d+\.\d+", p["question"])
        if "超时" in p["question"] and not version:
            pending.append("请补充客户端版本。")
        else:
            for r in safe:
                if (
                    r["kb_id"] == "it"
                    and version
                    and version[0] in r["text"]
                    and any(
                        w in r["text"] and w in p["question"] for w in ("超时", "同步")
                    )
                ):
                    add("ticket", "历史工单记载：" + r["text"], r)
                    break
    if not candidates and not pending and (row := direct_extract(p["question"], safe)):
        add("excerpt", "原文摘录：" + row["text"], row)
    return candidates, list(dict.fromkeys(pending))


def review(p, candidate, live, receipt):
    """Independently verify source type, row, amount, conditions and receipt."""
    k = candidate["key"]
    text = candidate["text"]
    if candidate["chunk"] and (not live or live["requires_review"]):
        return False
    needed = {
        "limit": "get_my_travel_grade",
        "grade": "get_my_travel_grade",
        "report": "summarize_travel",
        "balance": "get_my_leave_balance",
    }
    if k in needed and (not receipt or receipt["tool"] != needed[k] or p["other"]):
        return False
    if k in needed:
        data = candidate["proof"]
        if digest(data) != receipt["result_digest"] or not receipt["fresh"]:
            return False
        if k in ("grade", "limit") and not (
            data["as_of"] == p["as_of"]
            and data["valid_from"] <= p["as_of"]
            and (not data["valid_to"] or data["valid_to"] > p["as_of"])
        ):
            return False
    if k == "limit":
        value = table(live, p["city"], data["grade"])
        return (
            value is not None
            and text
            == f"{p['city']} · 本人 {data['grade']} 级住宿上限为 {value} 元/人/晚。"
        )
    if k in ("notice", "policy"):
        return text in live["text"] and live["kb_id"] == (
            "travel" if k == "notice" else "hr"
        )
    if k == "ticket":
        return live["kb_id"] == "it" and text == "历史工单记载：" + live["text"]
    if k == "excerpt":
        return (
            direct_extract(p["question"], [live]) is not None
            and text == "原文摘录：" + live["text"]
        )
    if k == "grade":
        return text == f"本人差旅等级为 {data['grade']} 级。"
    if k == "balance":
        return (
            text
            == f"截至 {today().isoformat()}，本人年假余额为 {data['balance']} 天。实际休假须经审批。"
            and data["unit"] == "天"
            and data["as_of"] == today().isoformat()
        )
    if k == "report":
        report = candidate["report"]
        if report != {k: v for k, v in data.items() if k != "record_ref"}:
            return False
        totals = "、".join(f"{v} {k}" for k, v in report["totals_by_currency"].items())
        if text != f"本人差旅支出 {report['record_count']} 笔。" + totals:
            return False
        return all(report[k] == v for k, v in p["quarter"].items()) and all(
            sum(g["amount"] for g in report["groups"] if g["currency"] == currency)
            == total
            for currency, total in report["totals_by_currency"].items()
        )
    return False
