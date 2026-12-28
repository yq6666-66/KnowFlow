"""Synthetic local identities, scope and versioned control plane."""

import os
import re
import secrets
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from .db import (
    ACCOUNTS,
    account,
    allowed,
    audit,
    begin_op,
    current_user,
    db,
    digest,
    finish_op,
    scope_revision,
    uid,
)
from .retrieval import embedding_profile, reranker_profile

router = APIRouter()
SIGNED_IN = Depends(current_user)
actions = ("read", "manage", "publish", "delete", "download")
configs = {
    "retrieval": (
        "检索 Agent",
        "prompt",
        "仅使用获准的当期资料，区分申请时限与住宿标准。",
    ),
    "business": ("业务执行 Agent", "prompt", "仅查询本人信息，不提交申请。"),
    "review": ("结果审核 Agent", "prompt", "逐项核对证据、适用条件、版本和单位。"),
    "primary": ("主生成模型", "generation", "外部调用关闭"),
    "backup": ("备用生成模型", "generation", "外部调用关闭"),
    "embedding": ("本地向量化", "embedding", "multilingual-e5-small"),
    "rerank": ("本地重排序", "rerank", "bge-reranker-base"),
    "mcp": ("业务工具", "mcp", "本地 stdio · 只读"),
}


def init_configs(c):
    for key, (name, kind, content) in configs.items():
        cid = uid()
        if c.execute(
            """INSERT INTO config_versions(config_id,id,name,kind,role,version,content)
        VALUES(%s,%s,%s,%s,%s,1,%s) ON CONFLICT DO NOTHING RETURNING id""",
            (cid, key, name, kind, key, content),
        ).fetchone():
            c.execute("INSERT INTO active_configs VALUES(%s,%s)", (key, cid))


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Mutation(Strict):
    request_id: str


class Login(Strict):
    user_id: str
    request_id: str | None = None


def admin(user=SIGNED_IN):
    if "admin" not in user["permissions"]:
        raise HTTPException(403, "需要管理权限")
    return user["user_id"]


ADMIN_USER = Depends(admin)


def lock(c):
    return c.execute(
        "SELECT version FROM policy_state WHERE id=1 FOR UPDATE"
    ).fetchone()["version"]


def bump(c, kb):
    c.execute(
        "UPDATE knowledge_bases SET policy_revision=policy_revision+1 WHERE kb_id=%s",
        (kb,),
    )
    return c.execute(
        "UPDATE policy_state SET version=version+1 WHERE id=1 RETURNING version"
    ).fetchone()["version"]


@router.get("/health")
def health():
    with db() as c:
        c.execute("SELECT 1")
    return {
        "status": "ok",
        "models": {"embedding": embedding_profile(), "rerank": reranker_profile()},
        "generation": "local_demo"
        if os.getenv("KF_DEMO", "1") == "1"
        else "sources_only",
    }


@router.get("/operations/health")
def operations_health(actor=ADMIN_USER):
    from .operations import health_summary

    return health_summary()


@router.get("/audit/events/{event_id}")
def read_audit_event(event_id: str, user=SIGNED_IN):
    """An explicit, unexpired per-event grant is required even for administrators."""
    actor = user["user_id"]
    with db() as c:
        row = c.execute(
            """SELECT e.event_id,e.actor_ref,e.action,e.target,e.result,e.created_at
            FROM audit_event_grants g JOIN audit_events e USING(event_id)
            WHERE g.event_id=%s AND g.user_id=%s AND g.revoked_at IS NULL
              AND g.granted_at<=clock_timestamp() AND g.expires_at>clock_timestamp()
              AND e.created_at>clock_timestamp()-interval '90 days'
            FOR SHARE OF g,e""",
            (event_id, actor),
        ).fetchone()
        # Never persist a raw request path supplied by an unauthorized reader.
        audit(c, actor, "audit_read", digest(event_id), "ok" if row else "denied")
    if not row:
        raise HTTPException(404, "记录不可用")
    row["actor_ref"] = digest(row["actor_ref"])
    row["target"] = digest(row["target"])
    return row


@router.get("/generation/status")
def generation_status(user=SIGNED_IN):
    from .deepseek import status

    return status()


@router.get("/auth/accounts")
def identities():
    return {
        "items": [{"user_id": k, "name": v[0], "role": k} for k, v in ACCOUNTS.items()]
    }


def revoke(c, request):
    c.execute(
        "UPDATE auth_sessions SET revoked_at=now() WHERE auth_session_id=%s",
        (digest(request.cookies.get("kf_session")),),
    )


@router.post("/auth/login")
def login(body: Login, request: Request, response: Response):
    with db() as c:
        user = account(c, body.user_id)
        token = secrets.token_urlsafe(32)
        revoke(c, request)
        c.execute(
            "INSERT INTO auth_sessions(auth_session_id,user_id) VALUES(%s,%s)",
            (digest(token), body.user_id),
        )
        audit(c, body.user_id, "login", "local")
        response.set_cookie(
            "kf_session", token, max_age=28800, httponly=True, samesite="strict"
        )
        return user


@router.post("/auth/logout")
def logout(request: Request, response: Response):
    with db() as c:
        revoke(c, request)
    response.delete_cookie("kf_session")
    return {"status": "ok"}


@router.get("/me")
def me(user=SIGNED_IN):
    return user


@router.get("/access/scope")
def scope(user=SIGNED_IN):
    return {"scope_revision": user["scope_revision"]}


@router.get("/knowledge-bases")
def bases(user=SIGNED_IN):
    with db() as c:
        rows = []
        for base in c.execute("SELECT * FROM knowledge_bases ORDER BY name").fetchall():
            perms = [
                a for a in actions if allowed(c, user["user_id"], base["kb_id"], a)
            ]
            if perms:
                rows.append({**base, "actions": perms})
        return {"items": rows}


class Base(Mutation):
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=500)


@router.post("/knowledge-bases")
@router.patch("/knowledge-bases/{kb_id}")
def save_base(body: Base, kb_id: str | None = None, user=SIGNED_IN):
    actor = user["user_id"]
    op = "base_edit" if kb_id else "base_create"
    with db() as c:
        lock(c)
        if (
            "manage" not in user["permissions"]
            if not kb_id
            else not allowed(c, actor, kb_id, "manage")
        ):
            raise HTTPException(403, "没有知识库管理权限")
        if old := begin_op(
            c, actor, op, body.request_id, dict(**body.model_dump(), kb_id=kb_id)
        ):
            return old
        if not kb_id:
            kb_id = uid()
            c.execute(
                "INSERT INTO knowledge_bases(kb_id,name,description) VALUES(%s,%s,%s)",
                (kb_id, body.name, body.description),
            )
            for a in actions:
                c.execute(
                    "INSERT INTO access_rules VALUES(%s,%s,'user',%s,%s,'allow')",
                    (uid(), kb_id, actor, a),
                )
            bump(c, kb_id)
        else:
            c.execute(
                "UPDATE knowledge_bases SET name=%s,description=%s WHERE kb_id=%s",
                (body.name, body.description, kb_id),
            )
        audit(c, actor, op, kb_id)
        return finish_op(
            c,
            actor,
            op,
            body.request_id,
            {"kb_id": kb_id, "name": body.name, "description": body.description},
        )


@router.get("/access/rules")
def rules(actor=ADMIN_USER):
    with db() as c:
        return {
            "items": c.execute(
                "SELECT * FROM access_rules ORDER BY kb_id,subject_id"
            ).fetchall(),
            "subjects": c.execute("""SELECT 'user' subject_type,user_id subject_id,name FROM users
                    UNION ALL SELECT 'department',department_id,name FROM departments""").fetchall(),
            "bases": c.execute(
                "SELECT kb_id,name FROM knowledge_bases ORDER BY name"
            ).fetchall(),
            "scope_revision": scope_revision(c),
        }


class Grant(Mutation):
    kb_id: str
    subject_type: Literal["user", "department"]
    subject_id: str
    action: Literal["read", "manage", "publish", "download", "delete"]
    effect: Literal["allow", "remove"]


def mutate_rule(c, p):
    key = (p["kb_id"], p["subject_type"], p["subject_id"], p["action"])
    if p["effect"] == "remove":
        c.execute(
            "DELETE FROM access_rules WHERE kb_id=%s AND subject_type=%s AND subject_id=%s AND action=%s AND effect='allow'",
            key,
        )
    else:
        c.execute(
            "INSERT INTO access_rules VALUES(%s,%s,%s,%s,%s,'allow') ON CONFLICT DO NOTHING",
            (uid(), *key),
        )


def _access_impact(c, p):
    """Bind a preview to each affected identity, including expiring memberships."""
    ids = (
        [p["subject_id"]]
        if p["subject_type"] == "user"
        else [
            r["user_id"]
            for r in c.execute(
                """SELECT user_id FROM memberships WHERE department_id=%s
                   AND valid_from<=now() AND (valid_to IS NULL OR valid_to>now())
                   ORDER BY user_id""",
                (p["subject_id"],),
            )
        ]
    )
    if not ids or any(i not in ACCOUNTS for i in ids):
        return None

    def rights():
        return [allowed(c, i, p["kb_id"], p["action"]) for i in ids]

    before = rights()
    with c.transaction(force_rollback=True):
        mutate_rule(c, p)
        after = rights()
    return digest([ids, before, after]), sum(before), sum(after)


@router.post("/access/previews")
def preview(body: Grant, actor=ADMIN_USER):
    with db() as c:
        v = lock(c)
        p = body.model_dump()
        if old := begin_op(c, actor, "preview", body.request_id, p):
            return old
        if not c.execute(
            "SELECT 1 FROM knowledge_bases WHERE kb_id=%s", (body.kb_id,)
        ).fetchone():
            raise HTTPException(404, "对象不可用")
        impact = _access_impact(c, p)
        if not impact:
            raise HTTPException(404, "对象不可用")
        p["impact_digest"], before, after = impact
        row = c.execute(
            "INSERT INTO access_previews(preview_id,actor_id,version,params) VALUES(%s,%s,%s,%s) RETURNING preview_id,expires_at",
            (uid(), actor, v, Jsonb(p)),
        ).fetchone()
        audit(
            c,
            actor,
            "revoke_preview" if body.effect == "remove" else "preview",
            row["preview_id"],
        )
        return finish_op(
            c,
            actor,
            "preview",
            body.request_id,
            dict(
                **row,
                scope_revision=v,
                affected_users=abs(after - before),
                before=before,
                after=after,
            ),
        )


class Apply(Mutation):
    preview_id: str
    scope_revision: int


@router.post("/access/changes")
def change(body: Apply, actor=ADMIN_USER):
    with db() as c:
        rev = lock(c)
        if old := begin_op(
            c, actor, "access_change", body.request_id, body.model_dump()
        ):
            return old
        row = c.execute(
            """SELECT * FROM access_previews WHERE preview_id=%s AND actor_id=%s AND expires_at>now() AND change_id IS NULL FOR UPDATE""",
            (body.preview_id, actor),
        ).fetchone()
        if not row or rev != body.scope_revision or row["version"] != rev:
            raise HTTPException(409, "预览已失效，请重新核对")
        p = row["params"]
        impact = _access_impact(c, p)
        if not impact or impact[0] != p.get("impact_digest"):
            raise HTTPException(409, "成员或授权范围已变化，请重新预览")
        mutate_rule(c, p)
        cid = uid()
        c.execute(
            "UPDATE access_previews SET change_id=%s WHERE preview_id=%s",
            (cid, body.preview_id),
        )
        audit(c, actor, "revoke" if p["effect"] == "remove" else "grant", cid)
        return finish_op(
            c,
            actor,
            "access_change",
            body.request_id,
            {
                "change_id": cid,
                "status": "applied",
                "scope_revision": bump(c, p["kb_id"]),
            },
        )


@router.get("/access/changes/{change_id}")
def get_change(change_id: str, actor=ADMIN_USER):
    with db() as c:
        row = c.execute(
            "SELECT change_id,version+1 scope_revision,'applied' status FROM access_previews WHERE change_id=%s AND actor_id=%s",
            (change_id, actor),
        ).fetchone()
        if row:
            return row
        raise HTTPException(404)


@router.get("/connections")
@router.get("/prompts/{key}/versions")
def versions(key: str | None = None, actor=ADMIN_USER):
    with db() as c:
        return {
            "items": c.execute(
                """SELECT v.*,a.config_id=v.config_id active FROM config_versions v JOIN active_configs a USING(id)
        WHERE (%s::text IS NULL AND v.kind<>'prompt') OR (v.kind='prompt' AND v.id=%s) ORDER BY v.id,v.version DESC""",
                (key, key),
            ).fetchall()
        }


class Version(Mutation):
    parent_version: int
    content: str = Field(min_length=1, max_length=2000)


class Activation(Mutation):
    version: int
    expected_version: int


@router.post("/prompts/{key}/versions")
@router.post("/connections/{key}/versions")
@router.post("/prompts/{key}/activate")
@router.post("/connections/{key}/activate")
def config_change(
    request: Request, key: str, body: Version | Activation, actor=ADMIN_USER
):
    create = request.url.path.endswith("/versions")
    if (
        create != isinstance(body, Version)
        or key not in configs
        or ("/prompts/" in request.url.path) != (configs[key][1] == "prompt")
    ):
        raise HTTPException(422)
    if create and re.search(
        r"(?i)https?://|sk-|bearer |api[_-]?key|password|secret|token\s*[:=]",
        body.content,
    ):
        raise HTTPException(422, "仅接受本地说明，禁止写入地址或密钥")
    op = "config_version" if create else "config_activate"
    with db() as c:
        if old := begin_op(
            c, actor, op, body.request_id, dict(key=key, **body.model_dump())
        ):
            return old
        pointer = c.execute(
            "SELECT config_id FROM active_configs WHERE id=%s FOR UPDATE", (key,)
        ).fetchone()
        if not pointer:
            raise HTTPException(409, "配置不可用")
        active = c.execute(
            "SELECT * FROM config_versions WHERE config_id=%s", (pointer["config_id"],)
        ).fetchone()
        if create:
            parent = c.execute(
                "SELECT * FROM config_versions WHERE id=%s AND version=%s",
                (key, body.parent_version),
            ).fetchone()
            if not parent:
                raise HTTPException(409, "父版本已变化")
            version = c.execute(
                "SELECT max(version)+1 n FROM config_versions WHERE id=%s", (key,)
            ).fetchone()["n"]
            cid = uid()
            c.execute(
                "INSERT INTO config_versions VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    cid,
                    key,
                    parent["name"],
                    parent["kind"],
                    key,
                    version,
                    body.content,
                    parent["config_id"],
                ),
            )
        else:
            if body.expected_version != active["version"]:
                raise HTTPException(409, "生效版本已变化")
            row = c.execute(
                "SELECT config_id FROM config_versions WHERE id=%s AND version=%s",
                (key, body.version),
            ).fetchone()
            if not row:
                raise HTTPException(404)
            cid, version = row["config_id"], body.version
            c.execute("UPDATE active_configs SET config_id=%s WHERE id=%s", (cid, key))
        audit(c, actor, op, cid)
        return finish_op(
            c,
            actor,
            op,
            body.request_id,
            {"config_id": cid, "version": version, "active": not create},
        )


@router.get("/requests/{request_id}")
def lookup(request_id: str, operation: str, user=SIGNED_IN):
    from .evaluations import lookup_request

    with db() as c:
        row = c.execute(
            """SELECT status,operation,request_id,result,created_at FROM operation_requests
            WHERE actor_id=%s AND operation=%s AND request_id=%s""",
            (user["user_id"], operation, request_id),
        ).fetchone()
        if not row:
            row = lookup_request(c, user["user_id"], operation, request_id)
        if not row:
            raise HTTPException(404, "未找到该请求")
        rights = {
            "document_upload": "manage",
            "document_category": "manage",
            "job_cancel": "manage",
            "job_retry": "manage",
            "version_publish": "publish",
            "deletion_preview": "delete",
            "document_delete": "delete",
        }
        if operation in rights:
            result = row["result"] or {}
            if operation == "job_retry" and result.get("stage") == "cleanup":
                rights[operation] = "delete"
            doc = c.execute(
                """SELECT d.kb_id FROM documents d LEFT JOIN document_versions v USING(document_id)
             LEFT JOIN ingest_jobs j USING(version_id) WHERE d.document_id=%s OR v.version_id=%s OR j.job_id=%s LIMIT 1""",
                (
                    result.get("document_id"),
                    result.get("version_id"),
                    result.get("job_id"),
                ),
            ).fetchone()
            if not doc or not allowed(
                c, user["user_id"], doc["kb_id"], rights[operation]
            ):
                raise HTTPException(404, "请求不可用")
        row["result"] = {
            k: v
            for k, v in (row["result"] or {}).items()
            if k.endswith("_id")
            or k in ("status", "state", "revision", "scope_revision", "version")
        }
        return jsonable_encoder(row)
