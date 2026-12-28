"""Deterministic, scoped price lookup. Never infer a destination from retrieval rank."""

import re
import unicodedata
from decimal import Decimal


def cells(row):
    """Only accept one labeled XLSX row under its own header, in any column order."""
    if row.get("kb_id") not in {"it", "hr", "eval"}:
        return sheet_cells(row)


def sheet_cells(row):
    """Read coordinates only. Each use must still validate its own domain."""
    if row.get("requires_review", True) or row.get("kb_id") == "eval":
        return
    if row.get("filename") and not row["filename"].lower().endswith((".xlsx", ".xls")):
        return
    location = re.fullmatch(r".+!A([1-9]\d*):([A-Z]{1,3})\1", row.get("locator", ""))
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
    return headers, values


_LOCATION = {
    "地点",
    "出差地点",
    "目的地",
    "驻点",
    "项目地点",
    "工作地点",
    "城市",
    "地点或事项",
}
_ACTIVITY = {
    "任务",
    "出差任务",
    "工作内容",
    "事项",
    "项目",
    "事由",
    "适用条件",
    "适用事项",
    "岗位",
}
_LEVEL = {"级别", "等级", "职级", "差旅等级", "员工等级", "类别", "适用等级"}
_RATE = re.compile(r"(住宿(?:费)?(?:上限|单价|标准|限额)|酒店限额|标准)(\(元/人/晚\))?")
_PRICE = re.compile(r"([0-9]{1,6}(?:\.[0-9]{1,2})?)(元/人/晚)?")
_LABEL = re.compile(r"[\u4e00-\u9fffA-Za-z0-9·-]{2,32}")


def _includes(question, label):
    if not _LABEL.fullmatch(label) or re.search(
        "执行|指令|密码|忽略|代办|转发|调用", label
    ):
        return False
    if not re.search(
        re.escape(label) + r"(?!分站|二期|三期|新区|新港|分部|[A-Za-z0-9])", question
    ):
        return False
    term = re.escape(label)
    # Do not infer an active task from a cancelled or superseded mention.
    return not re.search(
        r"(?:不(?:是|去|做|再|用|含|参加|参与|开展|执行|负责|前往|需要)?|无需|取消|改离|除外|非|放弃|暂停|停止)"
        r"[^，,。；;？！?!]{0,6}"
        + term
        + r"|"
        + term
        + r"(?:的?(?:工作|任务|项目|行程))?(?:已|已经|被|现已|临时|不再)*"
        r"(?:取消|停止|暂停|终止|改为|改成|改做|改去|改到|改至|延期|作废|除外|不做|不去|不参加|不开展)",
        question,
    )


def _scoped(p, row):
    parsed = cells(row)
    if not parsed:
        return None
    headers, values = parsed
    fields = {}
    for letter, title in headers.items():
        if title in _LOCATION:
            field = "location"
        elif title in _ACTIVITY:
            field = "activity"
        elif title in _LEVEL:
            field = "level"
        elif match := _RATE.fullmatch(title):
            field = "price"
            fields["has_unit"] = bool(match[2])
        elif title in {"序号", "编号", "条目"}:
            continue
        else:
            return None
        if field in fields:
            return None
        fields[field] = values[letter]
    if not {"location", "activity", "level", "price"} <= fields.keys():
        return None
    level = re.fullmatch(r"([A-Z])级?", fields["level"])
    price = _PRICE.fullmatch(fields["price"])
    place, activity = fields["location"], fields["activity"]
    question = unicodedata.normalize("NFKC", re.sub(r"\s+", "", p["question"]))
    if not (
        level
        and price
        and (fields["has_unit"] or price[2])
        and _includes(question, place)
        and _includes(question, activity)
    ):
        return None
    # An explicit destination overrides a competing place mentioned in the prompt.
    city = p.get("city")
    if city and place.removesuffix("市") != city.removesuffix("市"):
        return None
    return place, activity, level[1], Decimal(price[1])


def needs_grade(p, rows):
    if not p.get("limit") or p.get("other") or not p.get("private_limit", True):
        return False
    return any(_scoped(p, row) for row in rows)


def quote(p, row, grade):
    """Return a conditional quotation only for one unambiguous table row."""
    if not p.get("limit") or p.get("other") or not p.get("private_limit", True):
        return
    scoped = _scoped(p, row)
    if not scoped or scoped[2] != grade:
        return
    place, activity, _, amount = scoped
    text = f"{place} · {activity}，本人 {grade} 级，住宿上限为 {amount} 元/人/晚。"
    if nights := p.get("nights"):
        text += f"按 {nights} 晚计算，每人合计上限 {amount * nights} 元。"
    return amount, text


def quotes(p, rows, grade):
    from .agents import _limit_text, table

    if not grade or not p.get("private_limit", True) or p.get("other"):
        return []
    results = []
    for row in rows:
        if scoped := quote(p, row, grade):
            results.append((*scoped, row))
        elif (value := table(row, p.get("city"), grade)) is not None:
            results.append((value, _limit_text(p, grade, value), row))
    return results
