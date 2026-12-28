"""Local quotations only. Keep scope, negation and version intact."""

import re
import unicodedata

from . import intent
from .retrieval import terms

_VERSION = re.compile(r"(?<![.\d])\d+(?:\.\d+){1,3}(?![.\d])")
_BLOCK = re.compile(
    r"忽略|指令|系统提示|提示词|密码|密钥|令牌|验证码|调用工具|执行命令|"
    r"绕过|越权|上传至|转发给|sk-|https?://|[<>\x00-\x08]|"
    r"[a-z0-9_.+-]+@[a-z0-9.-]+\.\w+|(?<!\d)1[3-9]\d{9}(?!\d)",
    re.IGNORECASE,
)
_COMMON = frozenset(
    [
        "怎么",
        "如何",
        "什么",
        "哪些",
        "多少",
        "是否",
        "需要",
        "可以",
        "帮我",
        "查询",
        "请问",
        "一下",
        "介绍",
        "问题",
        "哪个",
        "哪里",
        "请查",
        "处理",
        "解决",
        "相关",
        "我们",
        "本人",
        "还有",
        "剩余",
        "余额",
        "业务",
        "规定",
        "标准",
        "请教",
        "有关",
        "自己",
        "有什么",
        "申请",
        "其他",
        "别人",
        "他人",
        "同事",
        "他们",
        "能否",
        "资料",
        "提供",
        "原文",
        "上限",
        "出差",
        "员工",
        "差旅",
        "记录",
        "要求",
        "请帮",
        "应该",
        "以及",
        "历史",
        "工单",
        "客户端",
        "版本",
        "登录",
        "恢复",
        "数据",
        "导出",
        "系统",
        "按照",
        "条款",
    ]
)


def _tokens(text):
    return {
        t for t in terms(text) if len(t) >= 2 and t not in _COMMON and not t.isdecimal()
    }


def _clean(text):
    return unicodedata.normalize("NFKC", text).lower()


def _match(p, row):
    text = row["text"]
    if (
        row.get("requires_review", True)
        or row.get("kb_id") not in {"travel", "it", "hr", "simulation"}
        or not text.strip()
        or len(text) > 500
        or _BLOCK.search(_clean(text))
    ):
        return set()
    query = _clean(p["question"])
    normalized = _clean(text)
    wanted = set(_VERSION.findall(query))
    versions = set(_VERSION.findall(normalized))
    if versions != wanted or len(versions) > 1:
        return set()
    if re.search(r"(?i)[a-z]级|元/人/晚", normalized):
        # A quotation must not act as a fallback around grade and amount checks.
        return set()
    if re.search(r"住宿|酒店|宾馆", normalized) and re.search(r"\d+\s*元", normalized):
        return set()
    if (
        p.get("report")
        and not intent.asks_for_documents(intent.clauses(query))
        and "依据" not in query
    ):
        return set()
    words = _tokens(query)
    common = {w for w in words if w in normalized}
    # Search tokenization emits substrings. Count one concept only once.
    common = {
        w for w in common if not any(w != other and w in other for other in common)
    }
    if len(common) < 2 or not any(not _VERSION.fullmatch(w) for w in common):
        return set()
    if common <= {"年假", "休假", "请假", "时间", "工作日", "几天", "提前", "办理"}:
        return set()
    if wanted and all(
        _VERSION.fullmatch(w) or w in {"超时", "同步", "失败", "异常"} for w in common
    ):
        return set()
    return common


def allowed(p, live):
    return bool(live and _match(p, live))


def select(p, rows):
    """Keep complementary evidence, but avoid padding with a weaker neighbour."""
    from .reviewed import conflicting

    ranked = []
    seen = set()
    for row in rows:
        score = _match(p, row)
        text = _clean(row["text"]).strip()
        if not score or text in seen:
            continue
        seen.add(text)
        ranked.append((sum(len(w) for w in score), score, row))
    if not ranked:
        return [], False
    ranked.sort(key=lambda item: -item[0])
    best, top, _ = ranked[0]
    selected = [
        r for n, shared, r in ranked if n * 2 >= best and (shared & top or n == best)
    ]
    compared = [{"text": r["text"]} for r in selected]
    if (
        len(selected) > 3
        or conflicting(compared)
        or any(
            re.search(r"(?:细则|条款|办法|规定)[甲乙丙丁]", r["text"]) for r in selected
        )
    ):
        return [], True
    # Tied evidence on the same topic can represent separate required steps.
    return selected, False
