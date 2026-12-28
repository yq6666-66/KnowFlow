"""Authorize every projection, including old answers, source links and drafts."""

import os
import re
from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from fastapi.encoders import jsonable_encoder
from psycopg.types.json import Jsonb
from pydantic import Field

from . import claim_binding, deepseek, reviewed
from .agents import plan
from .db import (
    account,
    allowed,
    audit,
    begin_op,
    current_user,
    db,
    finish_op,
    scope_revision,
    uid,
)
from .dispatcher import ACTIVE, receipt, terminal
from .management import Mutation, Strict
from .retrieval import fetch_chunk, today

router = APIRouter()
SIGNED_IN = Depends(current_user)


def actor(user=SIGNED_IN):
    if "chat" not in user["permissions"]:
        raise HTTPException(403, "无权使用会话")
    return user["user_id"]


CHAT_USER = Depends(actor)


def require(row):
    if not row:
        raise HTTPException(404, "内容不可用")
    return row


def session(c, user, sid, lock=False):
    return require(
        c.execute(
            "SELECT session_id,title,updated_at FROM sessions WHERE session_id=%s AND owner_id=%s AND updated_at>now()-interval '30 days'"
            + (" FOR UPDATE" if lock else ""),
            (sid, user),
        ).fetchone()
    )


class NewSession(Strict):
    title: str = Field(default="新会话", max_length=100)
    request_id: str | None = None


@router.get("/sessions")
def sessions(user=CHAT_USER):
    with db() as c:
        return {
            "items": c.execute(
                "SELECT session_id,title,updated_at FROM sessions WHERE owner_id=%s AND updated_at>now()-interval '30 days' ORDER BY updated_at DESC",
                (user,),
            ).fetchall()
        }


@router.post("/sessions")
def start(user=CHAT_USER, body: NewSession | None = None):
    body = body or NewSession()
    with db() as c:
        if body.request_id and (
            old := begin_op(c, user, "session", body.request_id, body.model_dump())
        ):
            session(c, user, old["session_id"])
            return old
        result = c.execute(
            "INSERT INTO sessions(session_id,owner_id,title) VALUES(%s,%s,%s) RETURNING session_id,title,updated_at",
            (uid(), user, body.title or "新会话"),
        ).fetchone()
        return (
            finish_op(c, user, "session", body.request_id, result)
            if body.request_id
            else result
        )


class Trip(Strict):
    city: str | None = Field(default=None, max_length=30)
    departure_date: date | None = None
    purpose: str | None = Field(default=None, max_length=500)


class Question(Mutation):
    question: str = Field(min_length=1, max_length=2000)
    knowledge_base_ids: list[str] | None = Field(default=None, max_length=100)
    trip_fields: Trip | None = None
    supersedes_turn_id: str | None = None
    generation_model: str | None = None
    reviewed_only: bool = Field(default=False, strict=True)
    allow_fallback: bool = Field(default=False, strict=True)
    model_planning: bool = Field(default=False, strict=True)


@router.post("/sessions/{sid}/messages", status_code=202)
def send(sid: str, body: Question, user=CHAT_USER):
    with db() as c:
        c.execute("SELECT version FROM policy_state WHERE id=1 FOR SHARE")
        session(c, user, sid, True)
        selected = body.knowledge_base_ids
        if selected is not None and (
            not selected or not all(allowed(c, user, k) for k in selected)
        ):
            raise HTTPException(403, "知识库范围不可用")
        if old := begin_op(
            c, user, "message", body.request_id, dict(**body.model_dump(), sid=sid)
        ):
            return old
        if (
            (body.allow_fallback or body.model_planning)
            and not body.reviewed_only
            or body.reviewed_only
            and not body.generation_model
        ):
            raise HTTPException(422, "请确认本轮仅使用已审核资料，并选择生成模型。")
        if body.generation_model is not None:
            if body.generation_model not in deepseek.MODELS or (
                not body.reviewed_only
                and (
                    body.question not in deepseek.CHAT
                    or selected is not None
                    or body.trip_fields is not None
                    or body.supersedes_turn_id
                )
            ):
                raise HTTPException(422, "自由问答需明确选择已审核的合成资料。")
            if not deepseek.status(body.generation_model)["enabled"]:
                raise HTTPException(409, "本次外部生成未启用或额度不足。")
        prior = body.supersedes_turn_id
        if prior:
            old = require(
                c.execute(
                    "SELECT state FROM turns WHERE turn_id=%s AND session_id=%s FOR UPDATE",
                    (prior, sid),
                ).fetchone()
            )
            if old["state"] in ACTIVE:
                terminal(c, prior, "superseded")
        if c.execute(
            "SELECT 1 FROM turns WHERE session_id=%s AND state=ANY(%s)",
            (sid, list(ACTIVE)),
        ).fetchone():
            raise HTTPException(409, "请先等待或停止当前轮次")
        memory = c.execute(
            """SELECT m.turn_id,m.facts,f.value purpose FROM summaries m
            JOIN publications p ON p.turn_id=m.turn_id
            JOIN messages msg USING(publication_id)
            LEFT JOIN drafts d USING(publication_id)
            LEFT JOIN draft_fields f ON f.draft_id=d.draft_id AND f.field_key='purpose'
            WHERE m.session_id=%s AND msg.origin='assistant'
            AND msg.created_at>now()-interval '30 days'
            AND (d.draft_id IS NULL OR d.edited_at>now()-interval '30 days')""",
            (sid,),
        ).fetchone()
        if (body.generation_model and not body.reviewed_only) or (
            memory and render(c, user, memory["turn_id"])["visibility"] != "visible"
        ):
            memory = None
        try:
            question = body.question
            # Only a direct reply to the last version clarification can inherit
            # symptoms. Never replay a prior tool request or broaden its scope.
            if not body.generation_model and re.fullmatch(
                r"\s*(?:我的)?(?:客户端)?(?:版本)?(?:是|为)?\s*[vV]?\d+\.\d+(?:\.\d+)?[。.!！]?\s*",
                question,
            ):
                previous = c.execute(
                    """SELECT r.params, t.state, t.scope_revision FROM turns t
                    JOIN turn_revisions r USING(turn_id,revision)
                    WHERE t.session_id=%s AND t.created_at>now()-interval '30 days'
                    ORDER BY t.created_at DESC LIMIT 1""",
                    (sid,),
                ).fetchone()
                if (
                    previous
                    and previous["state"] == "sources_only"
                    and previous["scope_revision"] == scope_revision(c)
                    and previous["params"].get("knowledge_base_ids") == selected
                ):
                    last = previous["params"]["plan"]
                    if (
                        last.get("ticket")
                        and not last.get("other")
                        and not re.search(r"\d+\.\d+", last["question"])
                        and not any(
                            last.get(k)
                            for k in ("leave", "report", "grade", "limit", "policy")
                        )
                    ):
                        question = last["question"] + " " + question
            p = plan(
                question,
                jsonable_encoder(body.trip_fields or {}),
                dict(**memory["facts"], purpose=memory["purpose"]) if memory else {},
            )
        except (ValueError, OverflowError):
            raise HTTPException(422, "请核对业务日期")
        tid = uid()
        opid = c.execute(
            "SELECT operation_id FROM operation_requests WHERE actor_id=%s AND operation='message' AND request_id=%s",
            (user, body.request_id),
        ).fetchone()["operation_id"]
        c.execute(
            """INSERT INTO turns(turn_id,session_id,operation_id,supersedes_turn_id,state,stage,scope_revision,deadline)
        VALUES(%s,%s,%s,%s,'queued','queued',%s,now()+interval '120 seconds')""",
            (tid, sid, opid, prior, scope_revision(c)),
        )
        snap = {
            r["id"]: r["config_id"] for r in c.execute("SELECT * FROM active_configs")
        }
        c.execute(
            "INSERT INTO turn_revisions VALUES(%s,1,%s,%s)",
            (
                tid,
                Jsonb(snap),
                Jsonb(
                    {
                        "plan": p,
                        "citation_binding": 1,
                        "generation_model": body.generation_model,
                        "reviewed_only": body.reviewed_only,
                        "allow_fallback": body.allow_fallback,
                        "model_planning": body.model_planning,
                        "knowledge_base_ids": selected,
                        "demo": os.getenv("KF_DEMO", "1") == "1",
                        "drill": os.getenv("KF_DRILL", ""),
                    }
                ),
            ),
        )
        c.execute(
            "INSERT INTO traces(trace_id,turn_id,status) VALUES(%s,%s,'queued')",
            (uid(), tid),
        )
        c.execute(
            "INSERT INTO messages(message_id,session_id,turn_id,origin,text) VALUES(%s,%s,%s,'user',%s)",
            (uid(), sid, tid, body.question),
        )
        c.execute(
            "UPDATE sessions SET updated_at=now(),title=CASE WHEN title='新会话' THEN %s ELSE title END WHERE session_id=%s",
            (body.question[:36], sid),
        )
        audit(c, user, "message", tid)
        result = finish_op(
            c,
            user,
            "message",
            body.request_id,
            {"turn_id": tid, "state": "queued", "revision": 1},
        )
    from .dispatcher import wake

    wake.set()
    return result


class Cancel(Mutation):
    expected_revision: int


@router.post("/turns/{tid}/cancel")
def cancel(tid: str, body: Cancel, user=CHAT_USER):
    with db() as c:
        row = require(
            c.execute(
                "SELECT t.* FROM turns t JOIN sessions s USING(session_id) WHERE turn_id=%s AND owner_id=%s FOR UPDATE OF t",
                (tid, user),
            ).fetchone()
        )
        if old := begin_op(
            c, user, "cancel", body.request_id, dict(**body.model_dump(), tid=tid)
        ):
            return old
        if row["revision"] != body.expected_revision or row["state"] not in ACTIVE:
            raise HTTPException(409, "轮次状态已变化")
        terminal(c, tid, "cancelled")
        audit(c, user, "cancel", tid)
        return finish_op(
            c,
            user,
            "cancel",
            body.request_id,
            {"turn_id": tid, "state": "cancelled", "revision": row["revision"]},
        )


def _live_document(c, user, source, when):
    hit = fetch_chunk(c, user, source, when)
    if hit and (when >= today() or fetch_chunk(c, user, source)):
        return hit


def _document_citation(ref, hit):
    return {
        "citation_id": ref,
        "kind": "document",
        "title": hit["title"],
        "version_id": hit["version_id"],
        "locator": hit["locator"],
        "text": hit["text"],
    }


def _claim_citations(c, user, tid, claim, params, when):
    """Project all dependencies together, or none, including on direct lookups."""
    key, value = claim["claim_key"], claim["value"]
    if not value or not value.get("text"):
        return []
    bound = params.get("citation_binding") or "binding" in value
    if (bound and (value.get("key") != key or not claim["approved"])) or (
        (key == "report") != (value.get("report") is not None)
    ):
        return []
    rows = c.execute(
        "SELECT * FROM claim_sources WHERE claim_id=%s ORDER BY chunk_id NULLS LAST",
        (claim["claim_id"],),
    ).fetchall()
    if sum(r["chunk_id"] is not None for r in rows) != int(
        claim_binding.needs_document(key)
    ) or sum(r["tool_call_id"] is not None for r in rows) != int(
        key in claim_binding.TOOLS
    ):
        return []
    live, record, refs = None, None, []
    for src in rows:
        ref = src["source_id"]
        if src["chunk_id"]:
            # Old document-only notes predate the chunk field in claim.value.
            if (bound or "chunk" in value or key in claim_binding.TOOLS) and src[
                "chunk_id"
            ] != value.get("chunk"):
                return []
            live = _live_document(c, user, src["chunk_id"], when)
            if (
                not live
                or live["requires_review"]
                or (
                    (bound or src["locator"] is not None)
                    and src["locator"] != live["locator"]
                )
                or (
                    params.get("knowledge_base_ids")
                    and live["kb_id"] not in params["knowledge_base_ids"]
                )
            ):
                return []
            refs.append(_document_citation(ref, live))
        else:
            if not src["tool_call_id"] or src["tool_call_id"] != value.get("tool"):
                return []
            record = receipt(c, user, tid, src["tool_call_id"])
            if (
                not record
                or record["tool"] != claim_binding.TOOLS[key]
                or record["receipt_ref"] != src["locator"]
            ):
                return []
            # The MCP lease controls reuse at publication. History shows an
            # approved snapshot, subject to today's ACL, never a new tool read.
            text = "只读查询已核实 · " + record["created_at"].isoformat()
            if bound:
                if not value.get("tool_text"):
                    return []
                text = value["tool_text"] + "\n" + text
            refs.append(
                {
                    "citation_id": ref,
                    "kind": "tool",
                    "title": "本人业务记录 · 合成",
                    "locator": record["tool"],
                    "text": text,
                }
            )
    if bound and value.get("binding") != claim_binding.fingerprint(value, live, record):
        return []
    return refs


def render(c, user, tid):
    c.execute("SELECT version FROM policy_state WHERE id=1 FOR SHARE")
    row = require(
        c.execute(
            """SELECT t.state,t.stage,t.revision,tr.trace_id,r.params,m.message_id,m.publication_id,m.text,
       m.created_at>now()-interval '30 days' AS publication_fresh
       FROM turns t JOIN sessions s USING(session_id) JOIN turn_revisions r USING(turn_id,revision) JOIN traces tr USING(turn_id)
       LEFT JOIN messages m ON m.turn_id=t.turn_id AND m.origin='assistant'
       WHERE t.turn_id=%s AND s.owner_id=%s AND s.updated_at>now()-interval '30 days' """,
            (tid, user),
        ).fetchone()
    )
    params = row["params"]
    when = date.fromisoformat(params["plan"]["as_of"])
    out = {
        "turn_id": tid,
        "revision": row["revision"],
        "state": row["state"],
        "stage": row["stage"],
        "visibility": "visible",
        "claims": [],
        "citations": [],
        "mode": "local_demo" if params["demo"] else "sources_only",
    }
    if "trace" in account(c, user)["permissions"]:
        out["trace_id"] = row["trace_id"]
    if model := params.get("generation_model"):
        out.update(mode="deepseek", model=model, usage=deepseek.usage(c, tid))
    if row["state"] not in ("published", "partial", "sources_only"):
        return out
    out["text"] = row["text"]
    if row["state"] in ("sources_only", "partial"):
        for src in c.execute(
            """SELECT concat(a.task_id,'.',h.chunk_id) source_id,h.chunk_id FROM retrieval_hits h JOIN agent_tasks a USING(task_id)
              WHERE a.turn_id=%s AND a.revision=%s AND (%s OR h.ranks ? 'conflict')
              ORDER BY (h.ranks ? 'conflict') DESC, (h.ranks->>'final_rank')::int LIMIT 3""",
            (tid, row["revision"], row["state"] == "sources_only"),
        ).fetchall():
            if hit := _live_document(c, user, src["chunk_id"], when):
                out["citations"].append(_document_citation(src["source_id"], hit))
        if row["state"] == "sources_only":
            return out
    pid = row["publication_id"]
    out["message_id"] = row["message_id"]
    claims = c.execute(
        """SELECT cl.*,i.verdict='pass' AND v.status='approved' approved
           FROM claims cl JOIN publication_claims pc USING(claim_id)
           JOIN publications p USING(publication_id)
           LEFT JOIN reviews v ON v.review_id=p.review_id AND v.turn_id=p.turn_id AND v.revision=p.revision
           LEFT JOIN review_items i ON i.review_id=v.review_id AND i.claim_id=cl.claim_id
           WHERE p.publication_id=%s AND p.turn_id=%s AND p.revision=%s
             AND cl.turn_id=p.turn_id AND cl.revision=p.revision ORDER BY claim_key""",
        (pid, tid, row["revision"]),
    ).fetchall()
    visible = {}
    for claim in claims:
        # The report amount also appears in the claim text. Expire both and
        # its receipt together before projecting any part of the answer.
        if claim["claim_key"] == "report" and not row["publication_fresh"]:
            continue
        cid = claim["claim_id"]
        refs = _claim_citations(c, user, tid, claim, params, when)
        if not refs:
            continue
        visible[cid] = (claim["claim_key"], claim["value"]["text"])
        out["citations"].extend(refs)
        out["claims"].append(
            {
                "claim_id": cid,
                "claim_key": claim["claim_key"],
                "text": claim["value"]["text"],
                "citation_ids": [i["citation_id"] for i in refs],
            }
        )
        if report := claim["value"].get("report"):
            out["report"] = dict(report_id=cid, **report)
    if not visible:
        out.pop("message_id", None)
        out["citations"].clear()
        return dict(out, visibility="hidden", text="来源或访问范围已变化，请重新提问。")
    if len(visible) != len(claims):
        out.update(state="partial", text="部分来源已不可用。")
    elif model:
        summary = c.execute(
            """SELECT summary,model FROM generated_summaries JOIN deepseek_attempts USING(attempt_id)
               JOIN publications p USING(publication_id)
               WHERE publication_id=%s AND prompt_version=%s AND %s
                 AND (SELECT count(*) FROM review_items WHERE review_id=p.review_id AND verdict='pass')=%s""",
            (
                pid,
                reviewed.VERSION
                if params.get("reviewed_only")
                else deepseek.CHAT_VERSION,
                row["publication_fresh"],
                len(visible),
            ),
        ).fetchone()
        if not summary and not out["usage"]["attempts"] and params.get("reviewed_only"):
            out["mode"] = "local_demo"
            out.pop("model", None)
        if summary:
            out["generated_text"] = summary["summary"]
            out["model"] = summary["model"]
    if d := c.execute(
        """SELECT draft_id,draft_revision FROM drafts
           WHERE publication_id=%s AND edited_at>now()-interval '30 days'""",
        (pid,),
    ).fetchone():
        fields = {
            f["field_key"]: f["value"]
            if f["field_key"] in ("purpose", "departure_date", "city")
            or visible.get(f["source_claim_id"]) == (f["field_key"], f["value"])
            else None
            for f in c.execute(
                "SELECT * FROM draft_fields WHERE draft_id=%s", (d["draft_id"],)
            )
        }
        if fields.get("notice") or fields.get("limit"):
            out["draft"] = dict(
                **d,
                turn_id=tid,
                fields=fields,
                missing_fields=[k for k, v in fields.items() if not v],
            )
    return out


def visible_message(conn, user_id, message_id):
    m = conn.execute(
        """SELECT m.* FROM messages m JOIN sessions s USING(session_id) WHERE m.message_id=%s
        AND s.owner_id=%s AND m.publication_id IS NOT NULL
        AND s.updated_at>now()-interval '30 days'""",
        (message_id, user_id),
    ).fetchone()
    if m and render(conn, user_id, m["turn_id"])["visibility"] == "visible":
        return m


@router.get("/turns/{tid}")
def turn(tid: str, user=CHAT_USER):
    with db() as c:
        return render(c, user, tid)


@router.get("/sessions/{sid}/messages")
def history(sid: str, user=CHAT_USER):
    with db() as c:
        session(c, user, sid)
        items = c.execute(
            """SELECT m.message_id,m.origin,m.text,m.turn_id,t.state FROM messages m JOIN turns t USING(turn_id)
        WHERE m.session_id=%s ORDER BY m.created_at""",
            (sid,),
        ).fetchall()
        for item in items:
            if item["origin"] == "assistant":
                item["result"] = render(c, user, item["turn_id"])
                item["text"] = item["result"].get("text", "")
        return {"items": items}


@router.get("/citations/{ref}")
def get_source(ref: str, user=CHAT_USER):
    with db() as c:
        row = require(
            c.execute(
                """SELECT cl.turn_id FROM claim_sources cs JOIN claims cl USING(claim_id) WHERE cs.source_id=%s
          UNION ALL SELECT t.turn_id FROM retrieval_hits h JOIN agent_tasks a USING(task_id) JOIN turns t ON a.turn_id=t.turn_id
          JOIN sessions s ON s.session_id=t.session_id WHERE s.owner_id=%s AND concat(a.task_id,'.',h.chunk_id)=%s
          AND (t.state='sources_only' OR (t.state='partial' AND h.ranks ? 'conflict')) LIMIT 1""",
                (ref, user, ref),
            ).fetchone()
        )
        return require(
            next(
                (
                    x
                    for x in render(c, user, row["turn_id"])["citations"]
                    if x["citation_id"] == ref
                ),
                None,
            )
        )


@router.get("/reports/{ref}")
def report(ref: str, user=CHAT_USER):
    with db() as c:
        row = require(
            c.execute(
                "SELECT turn_id FROM claims WHERE claim_id=%s AND claim_key='report'",
                (ref,),
            ).fetchone()
        )
        report = require(render(c, user, row["turn_id"]).get("report"))
        return require(report if report["report_id"] == ref else None)


def draft(c, user, did):
    row = require(
        c.execute(
            "SELECT turn_id FROM drafts JOIN publications USING(publication_id) WHERE draft_id=%s",
            (did,),
        ).fetchone()
    )
    return require(render(c, user, row["turn_id"]).get("draft"))


@router.get("/drafts/{did}")
def get_draft(did: str, user=CHAT_USER):
    with db() as c:
        return draft(c, user, did)


class Edit(Strict):
    purpose: str = Field(max_length=500)


class DraftEdit(Mutation):
    turn_id: str
    expected_draft_revision: int
    fields: Edit


@router.patch("/drafts/{did}")
def update(did: str, body: DraftEdit, user=CHAT_USER):
    with db() as c:
        c.execute("SELECT draft_id FROM drafts WHERE draft_id=%s FOR UPDATE", (did,))
        d = draft(c, user, did)
        if begin_op(
            c, user, "draft", body.request_id, dict(**body.model_dump(), did=did)
        ):
            return d
        if (
            d["turn_id"] != body.turn_id
            or d["draft_revision"] != body.expected_draft_revision
            or c.execute(
                """SELECT 1 FROM summaries m JOIN drafts d ON d.session_id=m.session_id
                WHERE d.draft_id=%s AND m.turn_id<>%s""",
                (did, body.turn_id),
            ).fetchone()
        ):
            raise HTTPException(409, "请核对最新草稿")
        c.execute(
            "UPDATE draft_fields SET value=%s WHERE draft_id=%s AND field_key='purpose'",
            (body.fields.purpose, did),
        )
        c.execute(
            "UPDATE drafts SET draft_revision=draft_revision+1,edited_at=now() WHERE draft_id=%s",
            (did,),
        )
        c.execute(
            "UPDATE sessions SET updated_at=now() WHERE session_id=(SELECT session_id FROM drafts WHERE draft_id=%s)",
            (did,),
        )
        audit(c, user, "draft", did)
        finish_op(c, user, "draft", body.request_id, {"draft_id": did})
        return draft(c, user, did)


@router.get("/traces/{ref}")
def trace(ref: str, principal=SIGNED_IN):
    user = principal["user_id"]
    with db() as c:
        if "trace" not in account(c, user)["permissions"]:
            raise HTTPException(403)
        row = require(
            c.execute(
                """SELECT tr.trace_id,tr.turn_id,tr.duration_ms,t.state status FROM traces tr
          JOIN turns t USING(turn_id) JOIN sessions s USING(session_id) WHERE trace_id=%s AND owner_id=%s AND t.created_at>now()-interval '30 days' AND s.updated_at>now()-interval '30 days' """,
                (ref, user),
            ).fetchone()
        )
        spans = c.execute(
            "SELECT span_id,stage,status,duration_ms,detail FROM spans WHERE trace_id=%s ORDER BY created_at",
            (ref,),
        ).fetchall()
        prompts = c.execute(
            """SELECT v.role,v.version,v.name FROM turn_revisions r JOIN config_versions v
          ON r.config_snapshot->>v.id=v.config_id JOIN turns t USING(turn_id,revision)
          WHERE r.turn_id=%s AND v.kind='prompt' ORDER BY v.role""",
            (row["turn_id"],),
        ).fetchall()
        plans = c.execute(
            "SELECT revision,decision FROM field_plans WHERE turn_id=%s ORDER BY revision",
            (row["turn_id"],),
        ).fetchall()
        return dict(
            **row,
            spans=spans,
            plans=plans,
            prompts=prompts,
            usage=deepseek.usage(c, row["turn_id"]),
        )
