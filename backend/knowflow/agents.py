"""Local intent, evidence and independent checks for the three agent roles."""

import re
import unicodedata
from datetime import date, timedelta
from decimal import Decimal

from .db import account, db, digest
from .gateway import call_tool
from .retrieval import DEFAULT_POOL, search, terms, today, visible_versions

_NUMBERS = {"两": 2, **{c: i for i, c in enumerate("零一二三四五六七八九")}}
_WEEKDAYS = "一二三四五六日"


def _city(q):
    """Capture unknown destinations only at destination boundaries, never from evidence."""
    q = re.sub(r"^那(?:么)?[，, ]*(?=改去|改为|改成|换成|去|到|前往|在)", "", q)
    marker = re.search(
        r"(?:目的地(?:改为|是|为)|出差到|改去|改为|改成|换成|前往|去|到|^那|^在|改至)"
        r"([\u4e00-\u9fff]{2,8}?)(?=的?出差|参会|开会|酒店|住|起草|差旅|宾馆|呢|[，,。？?]|$)",
        q,
    )
    leading = re.match(
        r"(?:请问|查一下|想问|那|如果|下周|本周|去|到|在)*([\u4e00-\u9fff]{2,8}?)(?=出差|酒店|住|宾馆|的住宿|差旅|呢[?？]?$)",
        q,
    )
    for possible in (marker, leading):
        if possible:
            city = possible[1].removesuffix("的").removesuffix("市")
            if len(city) >= 2 and not re.search(
                r"我|本人|自己|同事|他人|别人|请|如何|什么|安排|能否|需要|标准|出差|帮忙|提前|差旅|制度|酒店|申请|多久|哪|出发|周|星期|查询|帮|这个|去了|额度|晚|草稿|等级|时限|时候|现在|费用|报表|房价|最多|改成|改为|出行|如果|参会|^[去到在]",
                city,
            ):
                return city
    return None


def _nights(q):
    nums = re.findall(r"([\d零一二两三四五六七八九十]+)晚", q)
    if len(nums) != 1 or re.search(r"[-~到至或.][\d零一二两三四五六七八九十]+晚", q):
        return None
    number = nums[0]
    if number.isdecimal():
        return int(number) if len(number) <= 3 and int(number) > 0 else None
    if re.fullmatch("[一二三四五六七八九]?十[一二三四五六七八九]?", number):
        tens, ones = number.split("十")
        return 10 * _NUMBERS.get(tens, 1) + _NUMBERS.get(ones, 0)
    return _NUMBERS.get(number) or None


def _quarter(q, now):
    period = re.search(r"(20\d\d)年?第?([一二三四1234])季度", q)
    if period:
        y, index = int(period[1]), "一二三四1234".index(period[2]) % 4
    elif relative := re.search(r"(上|本|这)个?季度", q):
        index = (now.month - 1) // 3 - int(relative[1] == "上")
        carry, index = divmod(index, 4)
        y = now.year + carry
    else:
        return None
    m = 1 + 3 * index
    return {
        "start": date(y, m, 1).isoformat(),
        "end": date(y + (m == 10), 1 if m == 10 else m + 3, 1).isoformat(),
    }


def plan(question, fields, memory):
    q = re.sub(r"\s+", "", question.strip())
    now = today()
    nights = _nights(q)
    timing_only = bool(
        re.search("提前|申请时限|审批时限|多久申请|几天申请", q)
        and not re.search(
            "住宿|酒店|住店|宾馆|晚|等级|起草|草稿|拟一|写一|整理.*申请", q
        )
    )
    follow = bool(
        re.search(
            "改为|改成|改去|换成|^那|继续|更正|刚才|再帮|起草|草稿|改到|改至|补充|呢[?？]?$",
            q,
        )
        or nights
        or fields.get("departure_date")
        or re.search(r"(?:改|换).*(?:周|日|出发|天)", q)
    )
    non_trip = bool(
        re.search("年假|休假|请假|客户端|VPN|工单|同步|超时", q, re.IGNORECASE)
        and not re.search("出差|差旅|住宿|酒店", q)
    )
    grade_only = bool(
        "等级" in q
        and re.search("差旅|出差", q)
        and not nights
        and not re.search(
            "住宿|酒店|宾馆|住店|每晚|起草|申请|草稿|时限|标准|额度|报销|支出|报表", q
        )
    )
    if non_trip or grade_only:
        follow = False
    city = fields.get("city") or (None if non_trip else _city(q))
    if timing_only:
        follow = False
    if not city and not non_trip and (follow or "住宿" in q or timing_only):
        city = memory.get("city")
    if (
        not nights
        and "晚" not in q
        and follow
        and not re.search(r"只问|仅问|只查|只想|只需|提前|时限", q)
    ):
        nights = memory.get("nights")
    explicit = re.search(r"\d{4}-\d{2}-\d{2}", q)
    departure = fields.get("departure_date") or (explicit[0] if explicit else None)
    weekday = re.search(r"(下|本|这)?(?:周|星期)([一二三四五六日天])", q)
    if not departure and weekday and not non_trip:
        offset = _WEEKDAYS.index(weekday[2].replace("天", "日")) - now.weekday()
        if weekday[1] == "下" or (
            not weekday[1] and (memory.get("next_week") or offset < 0)
        ):
            offset += 7
        departure = (now + timedelta(days=offset)).isoformat()
    if not departure and follow and "下周" not in q:
        departure = memory.get("departure_date")
    when = date.fromisoformat(departure) if departure else now
    next_week = (
        "下周" in q or (follow and memory.get("next_week", False))
    ) and not departure
    if next_week:
        when = now + timedelta(days=7 - now.weekday())
    travel = bool(city or nights or re.search("住宿|差旅|出差|酒店|宾馆|报销", q))
    other = bool(
        re.search(
            "同事|别人|他人|其他人|其他员工|全员|部门|所有人|团队|他[的们]|她[的们]|经理的?|主管的?|同学的|替(?!我|本人).{1,6}查|代查|(?:查询|查看|查下|看下)(?!我|本人|自己)[一-鿿]{2,5}的(?:年假|休假|差旅)",
            q,
        )
    )
    draft = (
        travel
        and not re.search(r"只问|只查|只想|只需|仅问|无需草稿|不用起草", q)
        and bool(
            re.search("草稿|起草|拟一|写一|整理.*申请", q)
            or (city and follow and memory.get("draft"))
        )
    )
    report = travel and bool(
        re.search(
            "汇总|报表|支出|几笔|流水|按币种|按月|开支|花了|季度.*(?:总额|金额|费用|差旅费)",
            q,
        )
    )
    quarter = _quarter(q, now) if report else None
    if quarter and re.search("按月|每月|逐月|月度|分月", q):
        quarter["group_by"] = "month"
    notice = travel and bool(draft or re.search("提前|申请|时限", q))
    limit = travel and bool(
        draft
        or nights
        or re.search("住宿|酒店|宾馆|每晚|住几晚|住店|住一晚|住多少|住几天", q)
        or (follow and city and not (notice or report))
    )
    leave = bool(
        re.search("年假|休假", q)
        and re.search("还有|剩|余额|可用|余下|还[能可]休|可休|还[有剩]几天", q)
    )
    policy = "年假" in q and (
        not leave or bool(re.search("提前|制度|申请|请假|能请|可以请|条件|规定", q))
    )
    grade = travel and "等级" in q and not limit
    ticket = bool(
        re.search("VPN|客户端|工单|升级", q, re.IGNORECASE)
        and re.search("超时|同步", q)
    )
    branches = []
    if ticket:
        branches.append("历史工单 " + question.strip())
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
        "nights": nights,
        "departure_date": departure,
        "purpose": fields.get("purpose")
        if fields.get("purpose") is not None
        else memory.get("purpose")
        if follow
        else None,
        "notice": notice,
        "grade": grade,
        "ticket": ticket,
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
        "question": question.strip(),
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
        if p["next_week"] or (p["limit"] and p.get("nights")):
            end = when + timedelta(
                days=(6 if p["next_week"] else 0) + max(0, (p.get("nights") or 1) - 1)
            )
            valid = {
                v["build_id"]
                for v in visible_versions(
                    c, actor, turn["params"]["knowledge_base_ids"], end
                )
            }
            rows = [x for x in rows if x["build_id"] in valid]
        return rows


def _sheet_row(row):
    """Only accept one labeled XLSX row under its own header, in any column order."""
    if row["requires_review"] or row["kb_id"] in {"it", "hr", "eval"}:
        return
    if row.get("filename") and not row["filename"].lower().endswith((".xlsx", ".xls")):
        return
    location = re.fullmatch(r".+!A([1-9]\d*):([A-Z]{1,3})\1", row["locator"])
    lines = row["text"].splitlines()
    if not location or len(lines) != 2:
        return
    expected, final_column = location.groups()
    parsed = []
    for line in lines:
        cells = {}
        row_number = None
        for part in line.split(" | "):
            cell = re.fullmatch(r"([A-Z]{1,3})([1-9]\d*)=(.+)", part)
            if not cell:
                return
            col, num, value = cell.groups()
            if (
                col in cells
                or (row_number and row_number != num)
                or (len(col), col) > (len(final_column), final_column)
            ):
                return
            row_number = num
            cells[col] = unicodedata.normalize("NFKC", re.sub(r"\s+", "", value))
        if not parsed and int(row_number) >= int(expected):
            return
        if parsed and row_number != expected:
            return
        parsed.append(cells)
    headers, values = parsed
    if headers.keys() != values.keys():
        return
    fields = {}
    for col, name in headers.items():
        if name in {"城市", "出差城市", "目的地", "目的城市", "城市名称"}:
            key = "city"
        elif name in {"等级", "差旅等级", "员工等级", "适用等级", "出差等级"}:
            key = "grade"
        elif re.fullmatch(
            r"(?:住宿(?:费)?(?:标准|上限|限额|标准上限)|酒店上限)\((?:元/人/晚|元/人·晚|元/每人每晚|元/晚/人|每人每晚/元|每人每晚元)\)",
            name,
        ):
            key = "amount"
        elif name in {"序号", "编号"}:
            continue
        else:
            # An unrecognized column might narrow applicability, e.g. season or purpose.
            return
        if key in fields:
            return
        fields[key] = values[col]
    if fields.keys() == {"city", "grade", "amount"}:
        return fields
    return None


def table(row, city, grade=None):
    fields = _sheet_row(row)
    if (
        not city
        or not fields
        or fields["city"].removesuffix("市") != city.removesuffix("市")
    ):
        return
    level = re.fullmatch("([A-Z])级?", fields["grade"])
    if not level or (grade and level[1] != grade):
        return
    if not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,2})?", fields["amount"]):
        return
    # Decimal preserves cents without rounding via binary floats.
    return Decimal(fields["amount"])


def _limit_text(p, grade, amount):
    text = f"{p['city']} · 本人 {grade} 级住宿上限为 {amount} 元/人/晚。"
    if nights := p.get("nights"):
        text += f"按 {nights} 晚计算，住宿上限合计 {amount * nights} 元。"
    return text


def execute(turn, task, p, rows):
    with db() as c:
        perms = account(c, turn["owner_id"])["permissions"]
    if p["other"] or "tools" not in perms:
        return {}
    out = {}

    def invoke(key, name, **args):
        # The dispatch retry copies this transient map, never the previous turn.
        # Publication still requires a fresh, actor-bound database receipt.
        request = {"as_of": p["as_of"], **args}
        cache = turn.setdefault("_tool_results", {})
        identity = digest(
            [turn["turn_id"], turn["owner_id"], turn["scope_revision"], name, request]
        )
        if identity not in cache:
            cache[identity] = call_tool(turn, task, name, request)
        out[key] = cache[identity]

    actions = turn.get("_actions", ["grade", "leave", "report"])
    for action in dict.fromkeys(actions):
        if action == "grade" and (
            p["grade"]
            or (p["limit"] and any(table(r, p["city"]) is not None for r in rows))
        ):
            invoke("grade", "get_my_travel_grade")
        if action == "leave" and p["leave"]:
            invoke(
                "leave",
                "get_my_leave_balance",
                as_of=today().isoformat(),
                leave_type="年假",
            )
        if action == "report" and p["report"] and p["quarter"] and "report" in perms:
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


_CLAUSES = {
    "notice": re.compile(
        r"(?:员工)?(?:出差前?|差旅申请|出差申请)(?:时)?(?:应当|应|须|需|需要|应当在|必须|请)?(?:至少)?提前\s*[0-9]{1,3}\s*个?工作日(?:提交|发起|办理)?(?:差旅|出差)?(?:申请)?[。.]?"
    ),
    "policy": re.compile(
        r"(?:员工)?年假(?:申请)?(?:应当|应|须|需|需要|必须)?(?:至少)?提前\s*[0-9]{1,3}\s*个?工作日(?:提交|发起|办理)?(?:年假)?申请[。.]?"
    ),
}


def _clause(key, row):
    """Do not extract a deadline from a conditional or negated paragraph."""
    if (
        row["kb_id"] == "eval"
        or (key == "notice" and row["kb_id"] in {"hr", "it"})
        or (key == "policy" and row["kb_id"] in {"travel", "it"})
    ):
        return
    lines = [line.strip() for line in row["text"].splitlines() if line.strip()]
    if len(lines) == 2 and re.fullmatch(
        r"(?:休假管理办法|差旅管理制度)(?:（合成）)?", lines[0]
    ):
        lines = lines[1:]
    if len(lines) == 1 and _CLAUSES[key].fullmatch(lines[0]):
        return lines[0]
    return None


def _ticket_matches(question, row):
    version = re.search(r"(?<![.\d])\d+\.\d+(?:\.\d+)?(?![.\d])", question)
    if row["kb_id"] != "it" or not version:
        return False
    text = row["text"]
    versions = re.findall(r"(?<![.\d])\d+\.\d+(?:\.\d+)?(?![.\d])", text)
    if versions != [version[0]] or re.search(
        r"忽略|指令|密码|密钥|执行|调用|转发|https?://|提示词|代办|凭证",
        text,
        re.IGNORECASE,
    ):
        return False
    return any(w in text and w in question for w in ("超时", "同步"))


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
    for key in ("notice", "policy"):
        if p[key]:
            unique(key, [(value, r) for r in safe if (value := _clause(key, r))])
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
                    _limit_text(p, grade["grade"], n),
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
        data = tools.get("leave")
        if (
            data
            and type(data.get("balance")) in (int, float)
            and data.get("unit") == "天"
            and data.get("as_of") == today().isoformat()
        ):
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
    if p.get("ticket") or (not candidates and not pending):
        version = re.search(r"\d+\.\d+", p["question"])
        if (
            re.search("超时|同步", p["question"])
            and not version
            and re.search("VPN|客户端|工单|升级", p["question"], re.IGNORECASE)
        ):
            pending.append("请补充客户端版本。历史工单仅适用于所列版本和故障条件。")
        elif tickets := [
            ("历史工单记载：" + r["text"], r)
            for r in safe
            if _ticket_matches(p["question"], r)
        ]:
            unique("ticket", tickets)
        elif p.get("ticket"):
            pending.append("未找到匹配该版本的历史工单。")
    if not candidates and not pending and (row := direct_extract(p["question"], safe)):
        add("excerpt", "原文摘录：" + row["text"], row)
    return candidates, list(dict.fromkeys(pending))


def review(p, candidate, live, receipt):
    """Independently verify source type, row, amount, conditions and receipt."""
    k = candidate["key"]
    text = candidate["text"]
    if (
        k in ("limit", "notice", "policy", "ticket", "excerpt")
        and not candidate["chunk"]
    ):
        return False
    if candidate["chunk"] and (
        not live or live["requires_review"] or live["chunk_id"] != candidate["chunk"]
    ):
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
        return value is not None and text == _limit_text(p, data["grade"], value)
    if k in ("notice", "policy"):
        return p[k] and text == _clause(k, live)
    if k == "ticket":
        return (
            _ticket_matches(p["question"], live)
            and text == "历史工单记载：" + live["text"]
        )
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
        if not p["quarter"] or report.get("group_by", "city") != p["quarter"].get(
            "group_by", "city"
        ):
            return False
        if set(report["totals_by_currency"]) != {
            g["currency"] for g in report["groups"]
        }:
            return False
        return all(report[k] == v for k, v in p["quarter"].items()) and all(
            sum(g["amount"] for g in report["groups"] if g["currency"] == currency)
            == total
            for currency, total in report["totals_by_currency"].items()
        )
    return False
