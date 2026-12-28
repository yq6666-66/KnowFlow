"""Bundled MCP server. Reuse transport, never identities, arguments or results."""

import asyncio
import json
import os
import sys
from contextlib import ExitStack, asynccontextmanager, contextmanager
from threading import local

from .db import audit, db, digest, uid


@asynccontextmanager
async def _connection(call):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = {
        key: os.environ[key]
        for key in (
            "DATABASE_URL",
            "POSTGRES_PASSWORD",
            "SYSTEMROOT",
            "PATH",
            "PGOPTIONS",
            "KF_AUDIT_OFF",
        )
        if key in os.environ
    }
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "knowflow.business"],
        env={
            **env,
            **({"KF_CALL_ID": call} if call else {"KF_MCP_BOUND": "1"}),
            "PYTHONUTF8": "1",
        },
    )
    async with (
        stdio_client(server) as (reader, writer),
        ClientSession(reader, writer) as client,
    ):
        async with asyncio.timeout(10):
            await client.initialize()
        yield client


async def _read(client, name, args):
    async with asyncio.timeout(12):
        result = await client.call_tool(name, args)
    if result.isError:
        raise ValueError("tool failure")
    if result.structuredContent is not None:
        return result.structuredContent
    if len(result.content) != 1 or result.content[0].type != "text":
        raise ValueError("missing tool result")
    return json.loads(result.content[0].text)


async def _invoke(call, name, args):
    async with asyncio.timeout(15), _connection(call) as client:
        return await _read(client, name, args)


_worker = local()


@contextmanager
def worker_transport():
    # One long-lived MCP stdio connection per dispatch thread, lazily opened.
    with ExitStack() as stack:
        _worker.stack = stack
        try:
            yield
        finally:
            _worker.__dict__.clear()


def _invoke_bound(call, name, args):
    if not hasattr(_worker, "stack") or os.getenv("KF_MCP_REUSE", "1") != "1":
        return asyncio.run(_invoke(call, name, args))
    from anyio.from_thread import start_blocking_portal

    try:
        if not hasattr(_worker, "client"):
            portal = _worker.stack.enter_context(start_blocking_portal())
            _worker.portal = portal
            _worker.client = _worker.stack.enter_context(
                portal.wrap_async_context_manager(_connection(None))
            )
        return _worker.portal.call(
            _read,
            _worker.client,
            "bound_read",
            {"call_id": call, "operation": name, "arguments": args},
        )
    except Exception:  # noqa: BLE001 - failure is isolated at the MCP transport boundary
        # A lost receipt must not replay this operation. Reconnect on the next request.
        _worker.__dict__.pop("client", None)
        _worker.stack.close()
        raise RuntimeError("MCP unavailable") from None


def record_denial(conn, turn, decision):
    """Associate a blocked tool plan with its turn, without arguments or source text."""
    if any(step["action"] == "deny" for step in decision["steps"]):
        reason = (
            "subject_denied" if turn["params"]["plan"]["other"] else "permission_denied"
        )
        audit(conn, turn["owner_id"], "tool_denied", turn["turn_id"], reason)


def call_tool(turn, task, name, args):
    call = uid()
    with db() as c:
        # Commit intent before crossing the process boundary, even on a reused channel.
        audit(c, turn["owner_id"], "tool_request", call)
        c.execute(
            """INSERT INTO tool_calls(tool_call_id,turn_id,revision,task_id,tool,args_digest,status,scope_revision,expires_at)
        VALUES(%s,%s,%s,%s,%s,%s,'running',%s,now()+interval '20 seconds')""",
            (
                call,
                turn["turn_id"],
                turn["revision"],
                task,
                name,
                digest(args),
                turn["scope_revision"],
            ),
        )
    try:
        value = _invoke_bound(call, name, args)
        with db() as c:
            receipt = c.execute(
                "SELECT 1 FROM tool_receipts WHERE tool_call_id=%s AND receipt_ref=%s AND subject_id=%s",
                (call, value["record_ref"], turn["owner_id"]),
            ).fetchone()
            if receipt:
                return {**value, "tool_call_id": call}
    except (ExceptionGroup, TimeoutError, OSError, ValueError, KeyError, RuntimeError):
        with db() as c:
            c.execute(
                "UPDATE tool_calls SET status='unknown' WHERE tool_call_id=%s AND status='running'",
                (call,),
            )
    return None
