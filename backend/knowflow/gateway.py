"""Run only the bundled stdio server, once per authorized request."""

import asyncio
import json
import os
import sys

from .db import db, digest, uid


async def _invoke(call, name, args):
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
        )
        if key in os.environ
    }
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "knowflow.business"],
        env={**env, "KF_CALL_ID": call, "PYTHONUTF8": "1"},
    )
    async with (
        asyncio.timeout(15),
        stdio_client(server) as (reader, writer),
        ClientSession(reader, writer) as client,
    ):
        await client.initialize()
        result = await client.call_tool(name, args)
        if result.isError:
            raise ValueError("tool failure")
        if result.structuredContent is not None:
            return result.structuredContent
        if len(result.content) != 1 or result.content[0].type != "text":
            raise ValueError("missing tool result")
        return json.loads(result.content[0].text)


def call_tool(turn, task, name, args):
    call = uid()
    with db() as c:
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
        value = asyncio.run(_invoke(call, name, args))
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
