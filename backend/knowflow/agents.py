"""Local intent, evidence and independent checks for the three agent roles."""

import re
from datetime import date, timedelta
from decimal import Decimal

from . import intent, lodging, passages
from .db import account, db, digest
from .gateway import call_tool
from .retrieval import DEFAULT_POOL, search, terms, today, visible_versions

_NUMBERS = {"两": 2, **{c: i for i, c in enumerate("零一二三四五六七八九")}}
_WEEKDAYS = "一二三四五六日"


def _city(q):
    """Capture unknown destinations only at destination boundaries, never from evidence."""
    q = re.sub(r"^那(?:么)?[，, ]*(?=改去|改为|改成|换成|去|到|前往|在)", "", q)
    marker = re.search(
        r"(?:目的地(?:改为|是|为)|出差到|改去|改为|改成|换成|前往|去|到|^那|(?<!现)在|改至)"
        r"([\u4e00-\u9fff]{2,8}?)(?=的?出差|参会|开会|酒店|住|起草|差旅|宾馆|旅馆|呢|[，,。？?]|$)",
        q,
    )
    leading = re.match(
        r"(?:请问|帮我|查一下|查询|查下|查|想问|那|如果|下周|本周|去|到|在)*([\u4e00-\u9fff]{2,8}?)(?=出差|酒店|住|宾馆|旅馆|的住宿|差旅|呢[?？]?$)",
        q,
    )
    lookup = re.search(
        r"(?:查一下|查询|查下|查|核对|[，,。；;？！?!])([\u4e00-\u9fff]{2,6}?)(?=的?住宿|酒店|住店|宾馆|旅馆)",
        q,
    )
    for possible in (marker, lookup, leading):
        if possible:
            city = possible[1].removesuffix("的").removesuffix("市")
            if len(city) >= 2 and not re.search(
                r"我|本人|自己|同事|他人|别人|请|如何|什么|安排|能否|需要|标准|出差|帮忙|提前|差旅|制度|酒店|申请|多久|哪|出发|周|星期|查询|帮|这个|去了|额度|晚|草稿|等级|时限|时候|现在|费用|报表|房价|最多|改成|改为|出行|如果|参会|^[去到在]"
                r"|期间|场景|情形|情况下|按照|依据|适用|级别|档位|职级|审批|规定|政策|年假|年休假|季度|只查|仅查|本次|员工",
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
    # The gateway accepts one interval. Do not silently choose the first
    # quarter when the request compares multiple accounting periods.
    if len(re.findall(r"[上本这一二三四1234个]季|[Qq][1-4]", q)) != 1:
        return None
    period = re.search(
        r"(20\d\d年?|今年|去年)(?:第?([一二三四1234])季(?:度)?|[Qq]([1-4])(?!\d))",
        q,
    )
    if period:
        y = (
            now.year - int(period[1] == "去年")
            if period[1] in ("今年", "去年")
            else int(period[1].removesuffix("年"))
        )
        index = "一二三四1234".index(period[2] or period[3]) % 4
    elif relative := re.search(r"(上|本|这)(?:一?个|一)?季度", q):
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


def limit_needs_grade(p, rows):
    """Both the local planner and the executor require usable, scoped evidence."""
    return (
        p["limit"]
        and p.get("private_limit", True)
        and (
            any(table(row, p["city"]) is not None for row in rows)
            or lodging.needs_grade(p, rows)
        )
    )


def plan(question, fields, memory):
    q = re.sub(r"\s+", "", question.strip())
    now = today()
    nights = _nights(q)
    other = intent.restricted(q)
    parts = intent.clauses(q)
    grade, leave, report = intent.requested(q, parts, other)
    grade_rule = intent.personal_rule(q) and not other
    lodging_requested = bool(intent.LODGING.search(q))
    draft_requested = bool(re.search("起草|草稿|拟一|写一|整理.*申请", q))
    timing_only = bool(
        intent.NOTICE.search(q) and not intent.PRICE.search(q) and not draft_requested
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
        and not (intent.TRAVEL.search(q) or lodging_requested)
    )
    separate_request = bool(
        (
            grade
            or leave
            or report
            or re.search("等级|档位|职级|报表|季度|制度|规定|审批", q)
        )
        and not nights
        and not lodging_requested
        and not draft_requested
    )
    if non_trip or separate_request:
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
    travel = bool(city or nights or intent.TRAVEL.search(q) or lodging_requested)
    draft = (
        travel
        and not re.search(r"只问|只查|只想|只需|仅问|无需草稿|不用起草", q)
        and bool(draft_requested or (city and follow and memory.get("draft")))
    )
    quarter = _quarter(q, now) if report else None
    if quarter and re.search("按月|每月|逐月|月度|分月", q):
        quarter["group_by"] = "month"
    notice = travel and (
        draft
        or any(
            intent.NOTICE.search(part) and not intent.ANNUAL.search(part)
            for part in parts
        )
    )
    limit = (
        travel
        and not timing_only
        and bool(
            draft
            or nights
            or lodging_requested
            or (follow and city and not (notice or report))
        )
    )
    policy = bool(intent.ANNUAL.search(q)) and (
        not leave or bool(re.search("提前|制度|申请|请假|能请|可以请|条件|规定", q))
    )
    ticket = bool(
        re.search("VPN|客户端|工单|升级", q, re.IGNORECASE)
        and re.search("超时|同步", q)
    )
    branches = []
    if ticket:
        branches.append("历史工单 " + question.strip())
    if notice:
        branches.append("差旅管理制度 出差提前申请 工作日")
    if limit:
        branches.append(f"{city or ''} 住宿上限 等级 元 人 晚".strip())
    if policy:
        branches.append("年假申请 工作日")
    if grade_rule:
        branches.append(q)
    if not branches and other:
        if public := intent.public_part(q):
            branches = [public]
    elif not branches and (
        not (report or grade or leave or limit) or intent.asks_for_documents(parts)
    ):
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
        "grade_rule": grade_rule,
        "ticket": ticket,
        "limit": limit,
        "private_limit": limit and intent.private_limit(q, city, nights, draft),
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
    requested = intent.public_part(p["question"]) if p["other"] else p["question"]
    query = " ".join(dict.fromkeys([requested, *p["branches"]]))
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
    parsed = lodging.cells(row)
    if not parsed:
        return
    headers, values = parsed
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


def grade_needed(p, rows):
    return not p["other"] and (
        p["grade"]
        or limit_needs_grade(p, rows)
        or (p.get("grade_rule") and any(passages.graded(p, row) for row in rows))
    )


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
        if action == "grade" and grade_needed(p, rows):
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
        if (
            row["kb_id"] in ("travel", "it", "hr", "eval", "simulation")
            or row["requires_review"]
        ):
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


def propose(p, rows, tools, *, local_quotes=True):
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
    if not (
        isinstance(grade, dict)
        and grade.get("tool_call_id")
        and re.fullmatch("[A-Z]", str(grade.get("grade", "")))
    ):
        grade = None
    if p["limit"]:
        if not grade:
            if not p.get("private_limit", True):
                pending.append("未查询个人等级，请按制度原文核对适用条件。")
            elif not p["city"] and not lodging.needs_grade(p, safe):
                pending.append("请补充出差地点和适用条件。")
            else:
                pending.append("未核实适用的住宿表及本人等级，上限留空。")
        else:
            records = lodging.quotes(p, safe, grade.get("grade"))
            if len({text for _, text, _ in records}) == 1:
                _, text, r = records[0]
                add("limit", text, r, grade)
            else:
                pending.append("住宿标准缺失或存在冲突，暂不提供金额。")
    if p.get("grade_rule"):
        applicable = {
            r["text"]: r
            for r in safe
            if grade and passages.graded(p, r) == grade["grade"]
        }
        if len(applicable) == 1:
            row = next(iter(applicable.values()))
            add("grade_rule", passages.grade_text(row, grade["grade"]), row, grade)
        elif len(applicable) > 1:
            pending.append("同一等级有多条适用依据，可能存在冲突，请核对原文。")
        else:
            pending.append("未核实本人等级或对应的适用条件。")
    if p["grade"]:
        if grade:
            add("grade", f"本人差旅等级为 {grade['grade']} 级。", tool=grade)
        else:
            pending.append("本人等级尚未核实。")
    if p["leave"]:
        from .leave import balance_text

        data = tools.get("leave")
        if (
            not p["other"]
            and isinstance(data, dict)
            and data.get("tool_call_id")
            and type(data.get("balance")) in (int, float)
            and Decimal(str(data["balance"])).is_finite()
            and data.get("unit") == "天"
            and data.get("as_of") == today().isoformat()
        ):
            add("balance", balance_text(p["question"], data), tool=data)
        else:
            pending.append("余额未核实，仅允许查询本人。")
    if p["report"]:
        data = tools.get("report")
        if (
            isinstance(data, dict)
            and data.get("tool_call_id")
            and type(data.get("record_count")) is int
            and isinstance(data.get("totals_by_currency"), dict)
        ):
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
    elif (
        local_quotes
        and not (p["draft"] or p["notice"] or p.get("ticket") or p.get("grade_rule"))
        and not any(c["chunk"] for c in candidates)
        and not any("冲突" in reason or "版本" in reason for reason in pending)
    ):
        # A supported policy can coexist with a balance or a refusal. No new
        # tool or external model call is permitted by an extracted passage.
        selected, conflict = passages.select(p, safe)
        if conflict:
            pending.append("检索到不同规定，条款存在冲突或适用范围不清，请核对原文。")
        elif not p["limit"]:
            for index, row in enumerate(selected, 1):
                add(f"local_quote_{index}", "原文摘录：" + row["text"], row)
    return candidates, list(dict.fromkeys(pending))


def review(p, candidate, live, receipt):
    """Independently verify source type, row, amount, conditions and receipt."""
    try:
        return _review_claim(p, candidate, live, receipt) is True
    except (KeyError, TypeError, ValueError, OverflowError):
        # Malformed tool data or a missing source invalidates just this field.
        return False


def _review_claim(p, candidate, live, receipt):
    from . import claim_binding

    k = candidate["key"]
    text = candidate["text"]
    if (
        not isinstance(text, str)
        or not text
        or (candidate["report"] is not None) != (k == "report")
        or (candidate["chunk"] is not None) != claim_binding.needs_document(k)
        or (candidate["tool"] is not None) != (k in claim_binding.TOOLS)
        or (candidate["proof"] is not None) != (k in claim_binding.TOOLS)
        or (live is not None) != claim_binding.needs_document(k)
        or (receipt is not None) != (k in claim_binding.TOOLS)
    ):
        return False
    if live is not None and (
        not candidate["chunk"]
        or live["requires_review"] is not False
        or live["chunk_id"] != candidate["chunk"]
    ):
        return False
    if k in claim_binding.TOOLS:
        if not claim_binding.verify_tool(p, candidate, receipt, today()):
            return False
        if k == "grade_rule":
            level = candidate["proof"]["grade"]
            return passages.graded(p, live) == level and text == passages.grade_text(
                live, level
            )
        if k != "limit":
            return True
        from .lodging import quote

        grade = candidate["proof"]["grade"]
        value = table(live, p["city"], grade)
        if value is not None:
            return text == _limit_text(p, grade, value)
        result = quote(p, live, grade)
        return result is not None and text == result[1]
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
    if re.fullmatch(r"local_quote_[123]", k):
        from .passages import allowed

        return text == "原文摘录：" + live["text"] and allowed(p, live) is True
    return False
