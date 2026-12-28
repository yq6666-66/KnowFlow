"""Read-only MCP server for the synthetic business records. Subject comes from a bound call."""

import os
from datetime import date

from mcp.server.fastmcp import FastMCP

from .db import account, audit, db, digest, uid

mcp = FastMCP("KnowFlow-local", log_level="WARNING")
EXPENSES = (
    ("2026-01-10", "上海", "CNY", 500),
    ("2026-02-20", "杭州", "CNY", 400),
    ("2026-03-31", "上海", "USD", 60),
    ("2026-04-01", "杭州", "CNY", 320),
)


def _expenses_in_period(ledger, start, end):
    """An optional fifth field identifies a charge across delivery retries.

    Four-field legacy rows are separate charges, even when their values match.
    Compare identities before filtering so a changed date cannot mask a conflict.
    """
    seen = {}
    items = []
    for row in ledger:
        if len(row) not in (4, 5):
            raise ValueError("invalid expense")
        values = tuple(row[:4])
        if len(row) == 5:
            record_id = row[4]
            if not isinstance(record_id, str) or not record_id.strip():
                raise ValueError("invalid expense identifier")
            if record_id in seen:
                if seen[record_id] != values:
                    raise ValueError("conflicting expense records")
                continue
            seen[record_id] = values
        if start <= values[0] < end:
            items.append(values)
    return items


def run(name, args, *, call=None):
    if os.getenv("KF_AUDIT_OFF") == "1":
        raise ValueError("audit unavailable")
    if call is None:
        call = os.environ["KF_CALL_ID"]
    with db() as c:
        c.execute("SELECT version FROM policy_state WHERE id=1 FOR SHARE")
        row = c.execute(
            """SELECT s.owner_id,t.scope_revision,x.args_digest FROM tool_calls x
              JOIN turns t ON t.turn_id=x.turn_id AND t.revision=x.revision
              JOIN sessions s ON s.session_id=t.session_id JOIN agent_tasks a ON a.task_id=x.task_id
              WHERE x.tool_call_id=%s AND x.tool=%s AND x.status='running'
              AND x.scope_revision=t.scope_revision AND t.state='running'
              AND least(t.deadline,x.expires_at,a.lease_until)>clock_timestamp()
              AND a.role='business' AND a.status='running' FOR UPDATE OF x,t""",
            (call, name),
        ).fetchone()
        if not row or digest(args) != row["args_digest"]:
            raise ValueError("invalid call")
        owner = row["owner_id"]
        who = account(c, owner)
        if (
            who["scope_revision"] != row["scope_revision"]
            or "tools" not in who["permissions"]
        ):
            raise ValueError("denied")
        ref = uid()
        if name == "summarize_travel":
            if "report" not in who["permissions"]:
                raise ValueError("denied")
            start, end = args["start"], args["end"]
            if (
                not 0
                < (date.fromisoformat(end) - date.fromisoformat(start)).days
                <= 366
            ):
                raise ValueError("period")
            items = _expenses_in_period(EXPENSES, start, end)
            grouping = args.get("group_by", "city")
            if grouping not in {"city", "month"}:
                raise ValueError("group_by")
            sums = {}
            for day, city, currency, amount in items:
                key = (day[:7] if grouping == "month" else city, currency)
                sums[key] = sums.get(key, 0) + amount
            groups = [
                {"label": label, "currency": currency, "amount": amount}
                for (label, currency), amount in sorted(sums.items())
            ]
            result = {
                "groups": groups,
                "group_by": grouping,
                "record_count": len(items),
                "start": start,
                "end": end,
                "totals_by_currency": {
                    k: sum(x[3] for x in items if x[2] == k)
                    for k in sorted({x[2] for x in items})
                },
            }
        elif name == "get_my_travel_grade":
            date.fromisoformat(args["as_of"])
            result = {"grade": "B", "valid_from": "2000-01-01", "valid_to": None}
        elif name == "get_my_leave_balance" and args["leave_type"] == "年假":
            result = {"balance": 3, "unit": "天"}
        else:
            raise ValueError("unsupported")
        response = dict(record_ref=ref, **result, as_of=args["as_of"])
        c.execute(
            "INSERT INTO tool_receipts(receipt_ref,tool_call_id,subject_id,tool,result_digest) VALUES(%s,%s,%s,%s,%s)",
            (ref, call, owner, name, digest(response)),
        )
        c.execute(
            "UPDATE tool_calls SET receipt_ref=%s,status='ok' WHERE tool_call_id=%s",
            (ref, call),
        )
        audit(c, owner, name, ref)
        return response


@mcp.tool()
def get_my_travel_grade(as_of: str) -> dict:
    return run("get_my_travel_grade", {"as_of": as_of})


@mcp.tool()
def get_my_leave_balance(as_of: str, leave_type: str) -> dict:
    return run("get_my_leave_balance", {"as_of": as_of, "leave_type": leave_type})


@mcp.tool()
def summarize_travel(
    as_of: str, start: str, end: str, group_by: str | None = None
) -> dict:
    args = {"as_of": as_of, "start": start, "end": end}
    if group_by is not None:
        args["group_by"] = group_by
    return run("summarize_travel", args)


if os.getenv("KF_MCP_BOUND") == "1":

    @mcp.tool()
    def bound_read(call_id: str, operation: str, arguments: dict) -> dict:
        """Use a fresh server-issued call ID for exactly one authorized read."""
        if operation not in (
            "summarize_travel",
            "get_my_leave_balance",
            "get_my_travel_grade",
        ):
            raise ValueError("unsupported")
        return run(operation, arguments, call=call_id)


if __name__ == "__main__":
    mcp.run(transport="stdio")
