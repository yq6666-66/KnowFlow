"""Local, request-only checks for the three read-only business operations."""

import re

TRAVEL = re.compile(r"出差|差旅|旅费|报销")
LODGING = re.compile(r"住宿|酒店|宾馆|旅馆|房费|每晚|住店|住几晚|住多少|住几天")
ANNUAL = re.compile(r"年休?假|(?<![病事婚产])休假")
NOTICE = re.compile(r"提前|申请|时限|审批|报批|何时提交|什么时候提交")
PRICE = re.compile(r"上限|限额|住宿标准|酒店标准|最多|能报|每晚|多少钱|房费|房价")
_SELF = re.compile(r"我(?!们|司|方)|本人|自己|个人|当前(?:用户|账号)")
_GRADE = re.compile(r"等级|级别|职级|档位|档次|[哪几]一?[级档]|什么[级档]")
_PUBLIC = re.compile(
    r"制度|政策|规定|办法|流程|规则|定义|如何|怎么|在哪(?!一?[级档])|哪里|入口|时限"
    r"|计算方法|权限|示例|模板|原文|参考|要求|规范|开票|发票|所需材料|哪些材料|什么材料|操作手册"
)
_NO_READ = re.compile(
    r"(?:只|仅)(?:需|要|想)?(?:看|查|问|读|参考|根据)?(?:制度|规定|政策|条文|文档|原文)"
    r"|(?:不|不要|不用|无需|不必|禁止|别)(?:再|帮我|替我|给我|为我|直接|去){0,3}"
    r"(?:调用|查询?|看|读取|获取|核对|访问|统计|汇总)"
)


def restricted(q):
    """Do not substitute the current account for a different or delegated subject."""
    if re.search("年休?假", q) and re.search(
        r"[他她](?:们)?(?:想|计划|打算|要|准备|能|可以|还|休|请|年休?假)"
        r"|(?:代|替|帮)(?!我|本人|自己)[一-鿿]{2,4}(?:休|请|申请)"
        r"|(?:^|[，,。；;？！?!])(?:请问|帮|替|查(?:询|一下)?|如果|请帮我问问)*"
        r"(?!我|本人|自己|个人|当前|现在|打算|计划|准备|想|请|休|申请|今年|明天|下周|本周|年假)"
        r"(?![一-鿿]{0,3}(?:我|本人|自己))[一-鿿]{2,4}?"
        r"(?:想|计划|打算|要|准备|能否|可以|希望)(?:连续|再)?(?:休|请|申请)",
        q,
    ):
        return True
    q = re.sub(r"查(?:询|看)?(?:一下|下|一查)?|看(?:一下|下)", "查", q)
    # A recipient of a reply is not the subject of the requested record.
    q = re.sub(
        r"(?:告诉|告知|念给)我(?!(?:的|自己|本人|们))|请(?:提供|列出|显示|核对|确认)",
        "查",
        q,
    )
    return bool(
        re.search(
            r"同事|别人|他人|其他人|其他员工|全员|全体|部门|所有(?:人|员工)|团队|全公司|全组"
            r"|他[的们]|她[的们]|查[他她]|经理|主管|同学的|下属|工号|员工号"
            r"|替(?!我|本人).{1,6}查|代查|代办|代为|代提交|发给|发送到|群里"
            r"|(?:查|(?:^|[，,。；;？！?!])(?!请|查|帮|看|核|按|确认|告诉|那|需要))"
            r"(?![一-鿿]{0,4}(?:我|本人|自己|个人|季度|今年|去年|当前|现在|今天|目前))"
            r"[一-鿿]{2,5}的(?:年假|年休假|休假|差旅|出差|等级|职级)",
            q,
        )
    )


def clauses(q):
    # A question about a policy must not turn a separate balance request into
    # another policy question, or turn a separate application into a trip.
    return re.split(
        r"[，,。；;？！?!]|另外|顺便|同时|以及|并且|再(?=帮我)"
        r"|[和及与并](?=查询?|看|帮|申请|出差|差旅|休假|年休?假|我|本人)",
        q,
    )


def personal_rule(q):
    """A user asks to apply a personal grade to a non-lodging travel rule."""
    if (
        not TRAVEL.search(q)
        or LODGING.search(q)
        or not _SELF.search(q)
        or not _GRADE.search(q)
        or _NO_READ.search(q)
        or re.search(
            r"[A-Za-z][级档]|划分|分为|评定|认定|各档|各级|统一标准|不同等级", q
        )
    ):
        return False
    return bool(
        re.search(
            r"(?:按|根据|依据|结合|依照|适用|对照|参照|以).{0,10}(?:等级|级别|档位|职级|档次)",
            q,
        )
    )


def public_part(q):
    """Only a distinct clause may survive a refusal to read a private record."""
    return "，".join(
        segment
        for segment in clauses(q)
        if len(segment) >= 3
        and not restricted(segment)
        and not wants_report(segment, True)
        and not re.search("查阅?余额|记录明细|私人|代查|代办|转发|发给", segment)
    )


def wants_grade(part):
    if not _GRADE.search(part) or re.search(r"[A-Za-z][级档]", part):
        return False
    if not TRAVEL.search(part) and not re.search(
        r"(?:我|本人|自己|个人)的?(?:当前|目前|现在)?(?:等级|级别|职级|档位|档次)", part
    ):
        return False
    if _PUBLIC.search(part) or re.search(
        r"划分|分为|分几|有哪些|哪几种|哪几类|几种|评定|认定|填写|需要.*[级档]|(?:各|不同)等?级",
        part,
    ):
        return False
    # "按我的等级查住宿" is a dependency. Only a separately requested
    # grade can be read before a relevant, usable price table is found.
    if re.search(r"(?:按|根据|依据|按照|结合).{0,9}(?:等级|级别|档位|职级)", part):
        return False
    if LODGING.search(part) or NOTICE.search(part):
        return bool(
            re.search(
                r"(?:查询?|核对|确认|告诉|查看|看看).{0,8}(?:等级|级别|职级|档位)"
                r"|(?:我|本人).{0,8}(?:属于|是|在|算)(?:哪|几|什么)",
                part,
            )
        )
    return bool(
        _SELF.search(part) or re.search(r"(?:出差|差旅)(?:等级|级别|档位)", part)
    )


def wants_balance(part, question=None):
    from .leave import comparing

    if not ANNUAL.search(part) or _PUBLIC.search(part):
        return False
    q = question or part
    if re.search(
        r"(?:不想|不用|不要|无需|禁止|别)(?:知道|核算|计算|算|考虑|核实|查).{0,6}(?:余额|余量|剩余|结余)",
        q,
    ):
        return False
    if (
        (_SELF.search(q) or re.match(r"(?:想|计划|准备|打算|请|休|年休?假)", q))
        and not re.search("结转|折算|计算|转赠|到期|有效期|审批|每年|工龄", part)
        and comparing(q)
    ):
        return True
    if re.search(
        r"结转|清零|计算|过期|每年|工龄|年限|折算|转赠|能否|保留|延期|顺延|累计|跨年|审批|有效期|到期",
        part,
    ):
        return False
    return bool(
        re.search(
            r"余额|余量|剩|可用|余下|结余|还[能可]休|可休|还有(?:几|多|没|[0-9])"
            r"|还有.{0,5}年休?假|年休?假还有|还[能可]请",
            part,
        )
        or (
            _SELF.search(part)
            and re.search(r"几天|多少天", part)
            and not NOTICE.search(part)
        )
    )


def wants_report(q, other):
    if not TRAVEL.search(q) or not (_SELF.search(q) or other) or _PUBLIC.search(q):
        return False
    return bool(
        re.search(
            r"汇总|报表|统计|支出|几笔|多少笔|流水|按币种|按月|开支|开销|花了|合计|总额"
            r"|(?:季|[Qq][1-4]).*(?:金额|费用|差旅费|报销了)",
            q,
        )
        and not re.search(r"报表(?:模板|填写|格式|怎么填)|统计口径|汇总规则", q)
    )


def private_limit(q, city, nights, draft):
    if _NO_READ.search(q) or re.search(
        r"[A-Za-z]级|[A-Za-z]档|各(?:个)?等级|不同等级|各档|不分等级|统一标准", q
    ):
        return False
    if _PUBLIC.search(q) and not PRICE.search(q):
        return False
    if draft:
        return True
    if re.search(r"预订|预定|审批|申请|时限|提前|流程|制度|政策|规定|办法", q):
        return bool(
            PRICE.search(q) and (_SELF.search(q) or nights or not _PUBLIC.search(q))
        )
    return bool(nights or (PRICE.search(q) and (city or _SELF.search(q))))


def requested(q, parts, other):
    read = not _NO_READ.search(q)
    return (
        read and any(wants_grade(part) for part in parts),
        read and any(wants_balance(part, q) for part in parts),
        read and any(wants_report(part, other) for part in parts),
    )


def asks_for_documents(parts):
    """Preserve a separate document lookup even if the business read is denied."""
    return any(
        _PUBLIC.search(part)
        or re.search("要求|操作|哪些|条件|指引|说明|规范|手册", part)
        for part in parts
    )
