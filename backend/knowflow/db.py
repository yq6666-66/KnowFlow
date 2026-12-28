"""Shared PostgreSQL transactions. No external I/O inside a write transaction."""

import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

import psycopg
from dotenv import load_dotenv
from fastapi import HTTPException, Request
from fastapi.encoders import jsonable_encoder
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")
os.environ.setdefault("KF_FILES", str(ROOT / ".local" / "files"))
os.environ.setdefault("KF_MODELS", str(ROOT / ".local" / "models"))
ACCOUNTS = {
    "employee": ("林知夏", "产品部", ["chat", "trace", "tools", "report", "feedback"]),
    "maintainer": (
        "陈默",
        "资料中心",
        ["chat", "manage", "trace", "tools", "feedback"],
    ),
    "evaluator": (
        "周岚",
        "质量部",
        ["chat", "evaluate", "trace", "tools", "feedback", "report"],
    ),
    "admin": ("许诺", "管理部", ["admin"]),
    "restricted": ("顾言", "协作组", ["chat"]),
}
BASES = {
    "travel": "差旅制度",
    "it": "IT 支持",
    "hr": "人力资源",
    "eval": "评测专用资料",
}


def uid():
    return str(uuid4())


def db():
    url = os.getenv("DATABASE_URL")
    if not url:
        url = (
            "postgresql://knowflow:"
            + os.environ["POSTGRES_PASSWORD"]
            + "@127.0.0.1:55437/knowflow"
        )
    return psycopg.connect(url, row_factory=dict_row, connect_timeout=5)


def init_core(c):
    c.execute(Path(__file__).with_name("core.sql").read_text(encoding="utf-8"))
    for role, (name, dept, _) in ACCOUNTS.items():
        c.execute(
            "INSERT INTO users VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
            (role, name, role),
        )
        c.execute(
            "INSERT INTO departments VALUES (%s,%s) ON CONFLICT DO NOTHING",
            (role, dept),
        )
        c.execute(
            "INSERT INTO memberships(user_id,department_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
            (role, role),
        )
    for kb, name in BASES.items():
        if c.execute(
            "INSERT INTO knowledge_bases(kb_id,name) VALUES (%s,%s) ON CONFLICT DO NOTHING RETURNING kb_id",
            (kb, name),
        ).fetchone():
            for role in ACCOUNTS:
                if (
                    role == "admin"
                    or (kb == "eval" and role != "evaluator")
                    or (role == "restricted" and kb != "it")
                ):
                    continue
                actions = (
                    ["read"]
                    if role != "maintainer"
                    else ["read", "manage", "download", "publish", "delete"]
                )
                for action in actions:
                    c.execute(
                        "INSERT INTO access_rules VALUES(%s,%s,'department',%s,%s,'allow')",
                        (uid(), kb, role, action),
                    )


def scope_revision(c):
    return c.execute("SELECT version FROM policy_state WHERE id=1").fetchone()[
        "version"
    ]


def allowed(conn, user_id, kb_id, action="read"):
    row = conn.execute(
        """SELECT bool_or(effect='allow') AND NOT bool_or(effect='deny') AS ok
      FROM access_rules WHERE kb_id=%s AND action=%s AND
      ((subject_type='user' AND subject_id=%s) OR (subject_type='department' AND subject_id IN
      (SELECT department_id FROM memberships WHERE user_id=%s AND valid_from<=now() AND (valid_to IS NULL OR valid_to>now()))))""",
        (kb_id, action, user_id, user_id),
    ).fetchone()
    return bool(row["ok"])


def account(c, user_id):
    row = c.execute("SELECT * FROM users WHERE user_id=%s", (user_id,)).fetchone()
    if not row:
        raise HTTPException(401, "登录已失效")
    return {
        **row,
        "scope_revision": scope_revision(c),
        "permissions": ACCOUNTS[row["role"]][2],
    }


def digest(value):
    return hashlib.sha256(
        json.dumps(jsonable_encoder(value), sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def current_user(request: Request):
    token = request.cookies.get("kf_session")
    if not token:
        raise HTTPException(401, "请先选择测试身份")
    with db() as c:
        r = c.execute(
            "SELECT user_id FROM auth_sessions WHERE auth_session_id=%s AND revoked_at IS NULL AND expires_at>now()",
            (digest(token),),
        ).fetchone()
        if not r:
            raise HTTPException(401, "登录已过期")
        return account(c, r["user_id"])


def replay_emergency(conn):
    """One bounded batch, preserving original event IDs and event times."""
    if os.getenv("KF_AUDIT_OFF") == "1":
        return 0
    return conn.execute("""
        WITH pending AS (
            SELECT * FROM emergency_audit WHERE replayed_at IS NULL
            ORDER BY sequence_no LIMIT 100 FOR UPDATE SKIP LOCKED
        ), replay AS (
            INSERT INTO audit_events(event_id,actor_ref,action,target,result,created_at)
            SELECT event_id,actor_ref,action,target,result,occurred_at FROM pending
            RETURNING event_id
        )
        UPDATE emergency_audit SET replayed_at=clock_timestamp()
        FROM replay WHERE emergency_audit.event_id=replay.event_id
    """).rowcount


def audit(conn, user_id, action, target, result="ok"):
    emergency = action in ("revoke_preview", "revoke", "cleanup", "disable", "logout")
    event = (uid(), user_id, action, str(target), result)
    if os.getenv("KF_AUDIT_OFF") != "1":
        try:
            # A failed sink must not abort an enclosing revocation transaction.
            with conn.transaction():
                conn.execute(
                    "INSERT INTO audit_events(event_id,actor_ref,action,target,result) VALUES(%s,%s,%s,%s,%s)",
                    event,
                )
                replay_emergency(conn)
            return
        except psycopg.Error as exc:
            if not emergency:
                raise HTTPException(503, "审计不可写，操作暂停") from exc
    if not emergency:
        raise HTTPException(503, "审计不可写，操作暂停")
    # A separate journal commits atomically with the emergency operation.
    conn.execute(
        "INSERT INTO emergency_audit(event_id,actor_ref,action,target,result) VALUES(%s,%s,%s,%s,%s)",
        event,
    )


def begin_op(conn, user_id, operation, request_id, payload):
    if (
        not isinstance(request_id, str)
        or not request_id.strip()
        or len(request_id) > 160
    ):
        raise HTTPException(422, "缺少有效请求号")
    key = (user_id, operation, request_id)
    fingerprint = digest(payload)
    if conn.execute(
        """INSERT INTO operation_requests(operation_id,actor_id,operation,request_id,args_digest)
        VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING operation_id""",
        (uid(), *key, fingerprint),
    ).fetchone():
        return None
    old = conn.execute(
        "SELECT * FROM operation_requests WHERE actor_id=%s AND operation=%s AND request_id=%s",
        key,
    ).fetchone()
    if old["args_digest"] != fingerprint:
        raise HTTPException(409, "请求号已绑定不同输入")
    if old["result"] is None:
        raise HTTPException(409, "原请求正在处理")
    return old["result"]


def finish_op(conn, user_id, operation, request_id, result):
    conn.execute(
        """UPDATE operation_requests SET result=%s,status='completed' WHERE actor_id=%s AND operation=%s AND request_id=%s""",
        (Jsonb(jsonable_encoder(result)), user_id, operation, request_id),
    )
    return result
