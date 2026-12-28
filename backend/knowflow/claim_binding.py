"""Bind an approved answer to its exact source row and read-only receipt."""

import math
import re
from datetime import date
from decimal import Decimal

from .db import digest

TOOLS = {
    "limit": "get_my_travel_grade",
    "grade_rule": "get_my_travel_grade",
    "grade": "get_my_travel_grade",
    "balance": "get_my_leave_balance",
    "report": "summarize_travel",
}


def needs_document(key):
    return key in ("limit", "grade_rule") or key not in TOOLS


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _report(p, candidate, data):
    period = p["quarter"]
    report = candidate["report"]
    if not period or not isinstance(report, dict):
        return False
    if digest(report) != digest({k: v for k, v in data.items() if k != "record_ref"}):
        return False
    fields = {"groups", "start", "end", "as_of", "record_count", "totals_by_currency"}
    if report.keys() - {"group_by"} != fields:
        return False
    grouping = report.get("group_by", "city")
    count, groups = report["record_count"], report["groups"]
    totals = report["totals_by_currency"]
    start, end = date.fromisoformat(report["start"]), date.fromisoformat(report["end"])
    if (
        grouping not in ("city", "month")
        or grouping != period.get("group_by", "city")
        or any(report[k] != v for k, v in period.items())
        or not 0 < (end - start).days <= 366
        or type(count) is not int
        or not isinstance(groups, list)
        or not isinstance(totals, dict)
        or count < len(groups)
        or bool(count) != bool(groups)
    ):
        return False
    seen, sums = set(), {}
    for row in groups:
        if not isinstance(row, dict) or row.keys() != {"label", "currency", "amount"}:
            return False
        label, currency, amount = row["label"], row["currency"], row["amount"]
        if (
            not isinstance(label, str)
            or not label.strip()
            or not re.fullmatch(r"[A-Z]{3}", currency)
            or not _number(amount)
            or (label, currency) in seen
        ):
            return False
        if grouping == "month":
            month = date.fromisoformat(label + "-01")
            if not start.replace(day=1) <= month < end:
                return False
        seen.add((label, currency))
        sums[currency] = sums.get(currency, Decimal(0)) + Decimal(str(amount))
    if sums.keys() != totals.keys() or not all(
        _number(v) and sums[k] == Decimal(str(v)) for k, v in totals.items()
    ):
        return False
    amounts = "、".join(f"{v} {k}" for k, v in totals.items())
    return candidate["text"] == f"本人差旅支出 {count} 笔。" + amounts


def verify_tool(p, candidate, receipt, today):
    """Validate the response, its request and exactly what the answer will display."""
    key, data = candidate["key"], candidate["proof"]
    if (
        p["other"]
        or not p["leave" if key == "balance" else key]
        or (key == "limit" and not p.get("private_limit", True))
        or not candidate["tool"]
        or not isinstance(data, dict)
        or not receipt
        or receipt["tool"] != TOOLS[key]
        or receipt["fresh"] is not True
        or digest(data) != receipt["result_digest"]
    ):
        return False
    request = {"as_of": p["as_of"]}
    if key == "balance":
        request = {"as_of": today.isoformat(), "leave_type": "年假"}
    if key == "report":
        request.update(p["quarter"])
    if data["as_of"] != request["as_of"]:
        return False
    # Pure proposal fixtures have no database handles. A persisted receipt
    # always supplies both handles and the digest of the actual MCP arguments.
    if (
        "receipt_ref" in receipt
        or "record_ref" in data
        or "tool_call_id" in receipt
        or "args_digest" in receipt
    ) and (
        not data["record_ref"]
        or data["record_ref"] != receipt["receipt_ref"]
        or candidate["tool"] != receipt["tool_call_id"]
        or digest(request) != receipt["args_digest"]
    ):
        return False
    if key == "report":
        return _report(p, candidate, data)
    if key == "balance":
        from .leave import balance_text

        return (
            _number(data["balance"])
            and data["unit"] == "天"
            and candidate["text"] == balance_text(p["question"], data)
        )
    when = date.fromisoformat(data["as_of"])
    return bool(
        re.fullmatch("[A-Z]", data["grade"])
        and date.fromisoformat(data["valid_from"]) <= when
        and (data["valid_to"] is None or when < date.fromisoformat(data["valid_to"]))
        and (
            key in ("limit", "grade_rule")
            or candidate["text"] == f"本人差旅等级为 {data['grade']} 级。"
        )
    )


def _tool_text(key, data):
    """Only project reviewed facts. Never retain the raw tool payload."""
    if key in ("limit", "grade", "grade_rule"):
        return f"{data['as_of']} 适用的本人差旅等级为 {data['grade']} 级。"
    if key == "balance":
        return f"截至 {data['as_of']}，本人年假余额为 {data['balance']} 天。"
    by = "月份" if data.get("group_by") == "month" else "城市"
    totals = "、".join(f"{v} {k}" for k, v in data["totals_by_currency"].items())
    groups = "、".join(
        f"{r['label']} {r['amount']} {r['currency']}" for r in data["groups"]
    )
    return (
        f"本人差旅支出，{data['start']} 至 {data['end']}（不含结束日），"
        f"共 {data['record_count']} 笔。"
        + (f"分币种合计 {totals}。按{by}汇总，{groups}。" if groups else "")
    )


def fingerprint(value, live, record):
    row = (
        [live[k] for k in ("chunk_id", "version_id", "locator", "text")]
        if live
        else None
    )
    tool = (
        [
            record[k]
            for k in (
                "tool_call_id",
                "tool",
                "receipt_ref",
                "args_digest",
                "result_digest",
            )
        ]
        if record
        else None
    )
    return digest([{k: v for k, v in value.items() if k != "binding"}, row, tool])


def approved_value(candidate, live, record):
    value = {k: candidate[k] for k in ("key", "text", "chunk", "tool", "report")}
    if record:
        value["tool_text"] = _tool_text(value["key"], candidate["proof"])
    value["binding"] = fingerprint(value, live, record)
    return value
