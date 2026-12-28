"""Compare one explicit leave duration with today's read-only receipt."""

import re
import unicodedata
from decimal import Decimal

_DIGITS = "零一二三四五六七八九"
_UNIT = r"(?:天|个?工作日)"
_VALUE = r"(?:[0-9]{1,3}(?:\.[0-9]{1,2})?|[一二两三四五六七八九十]{1,3}|半)"
_DAYS = re.compile(
    rf"(?<![\d零一二两三四五六七八九十百千万点负第.+\-–—~～/至到或、])"
    rf"({_VALUE}){_UNIT}(半?)(?![前内左右多余至到或、~～\-])"
)
_COMPARE = re.compile(
    r"(?<!能)够|充足|(?:余额|余量|天数)(?:是否|还|能否|能)?(?:足|不足|覆盖|满足)"
    r"|(?:还|相)?差(?:多少|几)|缺(?:多少|几)"
    rf"|(?:能不能|能否|可以|能)(?:连|再)?(?:请|休)(?:年休?假)?{_VALUE}{_UNIT}"
    rf"|(?:请|休|年休?假).{{0,6}}{_VALUE}{_UNIT}半?.{{0,12}}(?:还剩|剩余|剩多少|剩几)"
)


def comparing(q):
    """Keep a policy deadline or approval question separate from a personal read."""
    q = unicodedata.normalize("NFKC", q)
    relevant = ",".join(
        clause
        for clause in re.split(r"[,。;?!]", q)
        if not re.search("提前|时限|时间|审批|预留|预算|费用|报销", clause)
        or re.search("余额|余量|剩余|结余", clause)
    )
    return bool(
        re.search("年休?假", q)
        and _COMPARE.search(relevant)
        and re.search(r"天|工作日|小时|余额|余量|剩余|结余", relevant)
        and not re.search(r"病假|事假|婚假|产假|调休|加班|代休|其他假", q)
    )


def _days(q):
    # Reject alternatives and compound units before matching. A single suffix
    # in “三至五天” or “一天又四小时” must never become the requested duration.
    q = re.sub(rf"(?:至少)?提前{_VALUE}{_UNIT}", "", unicodedata.normalize("NFKC", q))
    if re.search(
        r"小时|钟头|分钟|时长|星期[一二三四五六日]?到|半日|\d,\d"
        r"|不是|并非|不想|不打算|不准备|不(?:要|会)?(?:请|休)|取消|改成|改为"
        r"|大约|大概|至少|至多|最多|不超|超过|将近|或是?|左右|上下|[~～±]"
        r"|(?:去年|明年|跨年|年底|截至|截止|到期|结转)",
        q,
    ):
        return None
    matches = list(_DAYS.finditer(q))
    if len(matches) != 1:
        return None
    match = matches[0]
    if not (
        re.search(
            r"(?:请(?:假)?|休(?:假)?|用|申请|年休?假|够|覆盖|满足|需要|计划|打算)(?:连续|连|共|一共|再)?$",
            q[: match.start()],
        )
        or re.match(r"的?年休?假", q[match.end() :])
    ):
        return None
    value, half = match.groups()
    value = value.replace("两", "二")
    if value == "半":
        return Decimal("0.5") if not half else None
    if re.fullmatch("[一二三四五六七八九]?十[一二三四五六七八九]?", value):
        tens, ones = value.split("十")
        days = Decimal((_DIGITS.index(tens) or 1) * 10 + _DIGITS.index(ones))
    elif len(value) == 1 and value in _DIGITS:
        days = Decimal(_DIGITS.index(value))
    elif value.isascii():
        days = Decimal(value)
    else:
        return None
    if days <= 0 or (half and "." in value):
        return None
    return days + Decimal("0.5") if half else days


def balance_text(question, data):
    """Recompute from request and receipt, never from a proposed difference."""
    base = f"截至 {data['as_of']}，本人年假余额为 {data['balance']} 天。"
    q = re.sub(r"\s+", "", question)
    if not comparing(q):
        return base
    days = _days(q)
    if days is None:
        return base + "请明确本次年假天数，暂无法判断余额是否足够。"
    delta = Decimal(str(data["balance"])) - days
    conclusion = (
        f"余额足够，预计还剩 {delta:f} 天"
        if delta >= 0
        else f"余额不足，还差 {-delta:f} 天"
    )
    return (
        base + f"计划休 {days:f} 天，{conclusion}。这里只核对余额，无法判断审批结果。"
    )
