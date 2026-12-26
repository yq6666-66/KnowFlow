"""P03–P05: immutable file versions, leased indexing and explicit publication."""

from __future__ import annotations

import hashlib
import os
import re
from datetime import date
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field

from . import export_policy
from .db import allowed, audit, begin_op, current_user, db, finish_op, uid
from .parsing import MAX_UPLOAD, ParseError, check_file, check_sensitive, parse_document
from .retrieval import (
    embed,
    embedding_profile,
    fetch_chunk,
    search,
    terms,
    today,
    vector_literal,
    visible_versions,
)

__all__ = [
    "cleanup_one",
    "fetch_chunk",
    "init_knowledge",
    "process_one",
    "router",
    "search",
    "seed_document",
]

router = APIRouter()
Actor = Annotated[dict, Depends(current_user)]


def init_knowledge(conn):
    conn.execute("""
        CREATE EXTENSION IF NOT EXISTS vector;
        CREATE TABLE IF NOT EXISTS documents (
            document_id text PRIMARY KEY, kb_id text NOT NULL REFERENCES knowledge_bases,
            title text NOT NULL, category text NOT NULL, revision bigint NOT NULL DEFAULT 1,
            deleted_at timestamptz, created_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS doc_by_kb ON documents(kb_id,created_at) WHERE deleted_at IS NULL;
        CREATE TABLE IF NOT EXISTS document_versions (
            version_id text PRIMARY KEY, document_id text NOT NULL REFERENCES documents,
            version_no int NOT NULL, filename text NOT NULL, storage_key text UNIQUE NOT NULL,
            content_digest text NOT NULL, effective_from date NOT NULL, effective_to date,
            published_at timestamptz, created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE(document_id,version_no), UNIQUE(document_id,version_id),
            CHECK(effective_to IS NULL OR effective_from < effective_to)
        );
        CREATE TABLE IF NOT EXISTS ingest_jobs (
            job_id text PRIMARY KEY, version_id text UNIQUE NOT NULL REFERENCES document_versions,
            actor_id text NOT NULL, status text NOT NULL, stage text NOT NULL, progress int NOT NULL,
            attempt int NOT NULL DEFAULT 1, revision bigint NOT NULL DEFAULT 1, error text,
            lease_token text, lease_until timestamptz, created_at timestamptz DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS job_poll ON ingest_jobs(status,created_at);
        CREATE TABLE IF NOT EXISTS job_attempts (
            job_id text REFERENCES ingest_jobs, attempt int, state text NOT NULL,
            started_at timestamptz DEFAULT now(), finished_at timestamptz,
            PRIMARY KEY(job_id,attempt)
        );
        CREATE TABLE IF NOT EXISTS index_builds (
            build_id text PRIMARY KEY, version_id text NOT NULL REFERENCES document_versions,
            job_id text NOT NULL, attempt int NOT NULL, embedding_profile text NOT NULL,
            built_at timestamptz DEFAULT now(), UNIQUE(version_id,build_id),
            UNIQUE(job_id,attempt), FOREIGN KEY(job_id,attempt) REFERENCES job_attempts
        );
        CREATE TABLE IF NOT EXISTS chunks (
            chunk_id text PRIMARY KEY, version_id text NOT NULL, build_id text NOT NULL,
            ordinal int NOT NULL, locator text NOT NULL, text text NOT NULL,
            requires_review boolean NOT NULL, search_vector tsvector NOT NULL,
            embedding vector(384) NOT NULL,
            FOREIGN KEY(version_id,build_id) REFERENCES index_builds(version_id,build_id),
            UNIQUE(build_id,ordinal)
        );
        CREATE INDEX IF NOT EXISTS chunk_version ON chunks(version_id);
        CREATE INDEX IF NOT EXISTS chunk_fts ON chunks USING gin(search_vector);
        CREATE TABLE IF NOT EXISTS version_releases (
            version_id text PRIMARY KEY, document_id text NOT NULL, build_id text NOT NULL,
            generation bigint GENERATED ALWAYS AS IDENTITY,
            FOREIGN KEY(document_id,version_id) REFERENCES document_versions(document_id,version_id),
            FOREIGN KEY(version_id,build_id) REFERENCES index_builds(version_id,build_id)
        );
        CREATE TABLE IF NOT EXISTS doc_previews (
            preview_id text PRIMARY KEY, actor_id text NOT NULL, document_id text REFERENCES documents,
            revision bigint NOT NULL, scope_revision bigint NOT NULL, expires_at timestamptz NOT NULL
        );
        CREATE TABLE IF NOT EXISTS document_cleanups (
            cleanup_id text PRIMARY KEY, document_id text UNIQUE NOT NULL REFERENCES documents,
            status text NOT NULL, updated_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    export_policy.initialize(conn)


def _file(key: str) -> Path:
    if not re.fullmatch("[A-Za-z0-9_-]+", key):
        raise ValueError("原件标识无效。")
    return Path(os.environ.get("KF_FILES", "data/files")).resolve() / key


def _not_found():
    raise HTTPException(404, "资料不可见或已失效。")


def _conflict(message="版本或任务状态已变化，请刷新后核对。"):
    raise HTTPException(409, message)


def _require(conn, user_id, kb_id, action="read"):
    if not allowed(conn, user_id, kb_id, action):
        _not_found()


def _document(conn, document_id, *, lock=False):
    result = conn.execute(
        "SELECT * FROM documents WHERE document_id=%s AND deleted_at IS NULL"
        + (" FOR UPDATE" if lock else ""),
        (document_id,),
    ).fetchone()
    if not result:
        _not_found()
    return result


_JOB = """
    SELECT j.*, d.document_id,d.kb_id,d.title,v.version_no,v.filename,v.storage_key,
           v.content_digest,v.effective_from,v.effective_to,v.published_at
    FROM ingest_jobs j JOIN document_versions v USING(version_id)
    JOIN documents d USING(document_id) WHERE d.deleted_at IS NULL
"""


def _get_job(conn, *, job_id=None, version_id=None, lock=False):
    condition = " AND j.job_id=%s" if job_id else " AND v.version_id=%s"
    args = (job_id or version_id,)
    result = conn.execute(_JOB + condition, args).fetchone()
    if not result:
        _not_found()
    if lock:
        _document(conn, result["document_id"], lock=True)
        result = conn.execute(_JOB + condition + " FOR UPDATE OF v,j", args).fetchone()
        if not result:
            _not_found()
    return result


def _safe_job(row):
    return {
        k: v
        for k, v in row.items()
        if k
        not in {
            "storage_key",
            "content_digest",
            "lease_token",
            "lease_until",
            "actor_id",
        }
    }


def _enqueue(
    conn, user_id, kb_id, filename, data, category, starts, ends, document_id=None
):
    if ends is not None and starts >= ends:
        raise HTTPException(422, "结束日期必须晚于生效日期。")
    if document_id:
        original = _document(conn, document_id, lock=True)
        if original["kb_id"] != kb_id:
            _not_found()
        version_no = conn.execute(
            """
            SELECT coalesce(max(version_no),0)+1 AS n FROM document_versions WHERE document_id=%s
        """,
            (document_id,),
        ).fetchone()["n"]
        conn.execute(
            "UPDATE documents SET revision=revision+1 WHERE document_id=%s",
            (document_id,),
        )
    else:
        document_id = uid()
        version_no = 1
        conn.execute(
            """
            INSERT INTO documents(document_id,kb_id,title,category) VALUES(%s,%s,%s,%s)
        """,
            (document_id, kb_id, Path(filename).stem, category),
        )
    version_id, job_id, key = uid(), uid(), uid()
    conn.execute(
        """
        INSERT INTO document_versions
            (version_id,document_id,version_no,filename,storage_key,content_digest,effective_from,effective_to)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
    """,
        (
            version_id,
            document_id,
            version_no,
            filename,
            key,
            hashlib.sha256(data).hexdigest(),
            starts,
            ends,
        ),
    )
    conn.execute(
        """
        INSERT INTO ingest_jobs(job_id,version_id,actor_id,status,stage,progress)
        VALUES (%s,%s,%s,'queued','queued',0)
    """,
        (job_id, version_id, user_id),
    )
    path = _file(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(data)
    return {
        "document_id": document_id,
        "version_id": version_id,
        "job_id": job_id,
        "attempt": 1,
        "revision": 1,
        "status": "queued",
    }


def _transition(conn, job_id, state, stage, progress, error=None):
    conn.execute(
        """
        UPDATE ingest_jobs SET status=%s,stage=%s,progress=%s,error=%s,
            revision=revision+1,updated_at=now(),lease_until=NULL,lease_token=NULL
        WHERE job_id=%s
    """,
        (state, stage, progress, error, job_id),
    )
    conn.execute(
        """
        UPDATE job_attempts a SET state=%s,finished_at=now() FROM ingest_jobs j
        WHERE a.job_id=j.job_id AND j.job_id=%s AND a.attempt=j.attempt
    """,
        (state, job_id),
    )


def _claim(conn, job_id=None):
    with conn.transaction():
        job = conn.execute(
            _JOB
            + """
            AND (j.status='queued' OR (j.status='processing' AND j.lease_until<clock_timestamp()))
            AND (%s::text IS NULL OR j.job_id=%s)
            ORDER BY j.created_at,j.job_id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
        """,
            (job_id, job_id),
        ).fetchone()
        if not job:
            return None
        if job["status"] == "processing":
            _transition(
                conn,
                job["job_id"],
                "failed",
                "interrupted",
                0,
                "处理进程中断，请核对后重试。",
            )
            return None
        job["lease_token"] = uid()
        conn.execute(
            """
            UPDATE ingest_jobs SET status='processing',stage='parsing',progress=10,
                lease_token=%s,lease_until=now()+interval '3 minutes',
                revision=revision+1,updated_at=now() WHERE job_id=%s
        """,
            (job["lease_token"], job["job_id"]),
        )
        conn.execute(
            "INSERT INTO job_attempts(job_id,attempt,state) VALUES (%s,%s,'processing')",
            (job["job_id"], job["attempt"]),
        )
        return job


def _heartbeat(conn, job, stage, progress):
    updated = conn.execute(
        """
        UPDATE ingest_jobs SET stage=%s,progress=%s,updated_at=now(),
              lease_until=clock_timestamp()+interval '3 minutes'
        WHERE job_id=%s AND status='processing' AND attempt=%s AND lease_token=%s
            AND lease_until>clock_timestamp()
    """,
        (stage, progress, job["job_id"], job["attempt"], job["lease_token"]),
    )
    return updated.rowcount == 1


def _original(job):
    path = _file(job["storage_key"])
    if not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_UPLOAD:
        raise ParseError("原件不可用，请重新上传。")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != job["content_digest"]:
        raise ParseError("原件与登记摘要不匹配，已停止读取。")
    return data


def _write_build(conn, job, parts, profile, vectors):
    build_id = uid()
    conn.execute(
        """
        INSERT INTO index_builds(build_id,version_id,job_id,attempt,embedding_profile)
        VALUES (%s,%s,%s,%s,%s)
    """,
        (build_id, job["version_id"], job["job_id"], job["attempt"], profile),
    )
    with conn.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO chunks
                (chunk_id,version_id,build_id,ordinal,locator,text,requires_review,
                 export_scope,scope_label,export_blocked,search_vector,embedding)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                setweight(to_tsvector('simple',%s),'B') || to_tsvector('simple',%s),%s::vector)
        """,
            [
                (
                    uid(),
                    job["version_id"],
                    build_id,
                    index,
                    item.locator,
                    item.text,
                    item.requires_review,
                    item.scope_id,
                    item.scope_label,
                    item.export_blocked,
                    " ".join(terms(job["title"] + " " + item.locator)),
                    " ".join(terms(item.text)),
                    vector_literal(vec),
                )
                for index, (item, vec) in enumerate(zip(parts, vectors, strict=True), 1)
            ],
        )
    _transition(conn, job["job_id"], "ready_for_publish", "ready_for_publish", 100)
    conn.execute(
        "UPDATE documents SET revision=revision+1 WHERE document_id=%s",
        (job["document_id"],),
    )


def process_one(conn, job_id=None, *, seed=False) -> bool:
    """Job lease is checked at every batch and again under the final write lock."""
    job = _claim(conn, job_id)
    if not job:
        return False
    try:
        if not seed and not allowed(conn, job["actor_id"], job["kb_id"], "manage"):
            raise ParseError("当前维护权限已失效，任务已停止。")
        parts = parse_document(job["filename"], _original(job))
        vectors = []
        profile = embedding_profile()
        for i in range(0, len(parts), 8):
            if not _heartbeat(conn, job, "embedding", 25 + i * 60 // len(parts)):
                return True
            vectors.extend(embed([p.text for p in parts[i : i + 8]], profile))
        with conn.transaction():
            current = _get_job(conn, job_id=job["job_id"], lock=True)
            if not _heartbeat(conn, job, "indexing", 90):
                return True
            if not seed and not allowed(conn, job["actor_id"], job["kb_id"], "manage"):
                raise ParseError("当前维护权限已失效，任务已停止。")
            _write_build(conn, current, parts, profile, vectors)
    except Exception as exc:
        if seed:
            raise
        reason = (
            str(exc)
            if isinstance(exc, ParseError)
            else "解析或索引失败，请检查文件与本地模型配置。"
        )
        with conn.transaction():
            if _heartbeat(conn, job, "failed", 0):
                _transition(conn, job["job_id"], "failed", "failed", 0, reason)
    return True


def _publish(conn, job):
    if job["status"] != "ready_for_publish":
        _conflict("仅双路索引就绪且未取消的版本可以发布。")
    if job["effective_to"] and job["effective_to"] <= today():
        _conflict("版本已过期，不能发布。")
    _original(job)
    build = conn.execute(
        """
        SELECT b.* FROM index_builds b
        WHERE b.version_id=%s AND b.job_id=%s AND b.attempt=%s
            AND EXISTS (SELECT 1 FROM chunks c WHERE c.build_id=b.build_id)
    """,
        (job["version_id"], job["job_id"], job["attempt"]),
    ).fetchone()
    if not build or build["embedding_profile"] != embedding_profile():
        _conflict("构建或模型版本已变化，请重新导入。")
    if conn.execute(
        """
        SELECT 1 FROM document_versions WHERE document_id=%s
          AND published_at IS NOT NULL AND (version_no>%s OR effective_from>%s)
    """,
        (job["document_id"], job["version_no"], job["effective_from"]),
    ).fetchone():
        _conflict("已有更新或生效日更晚的发布版，请核对发布顺序。")
    generation = conn.execute(
        """
        INSERT INTO version_releases(version_id,document_id,build_id)
        VALUES (%s,%s,%s) RETURNING generation
    """,
        (job["version_id"], job["document_id"], build["build_id"]),
    ).fetchone()["generation"]
    conn.execute(
        "UPDATE document_versions SET published_at=now() WHERE version_id=%s",
        (job["version_id"],),
    )
    conn.execute(
        "UPDATE documents SET revision=revision+1 WHERE document_id=%s",
        (job["document_id"],),
    )
    _transition(conn, job["job_id"], "published", "published", 100)
    return {
        "version_id": job["version_id"],
        "document_id": job["document_id"],
        "status": "scheduled" if job["effective_from"] > today() else "active",
        "generation": generation,
    }


def seed_document(conn, kb_id, filename, content: bytes, user_id):
    check_file(filename, content)
    with conn.transaction():
        existing = conn.execute(
            """
            SELECT v.document_id,v.version_id,j.job_id FROM document_versions v
            JOIN documents d USING(document_id) JOIN ingest_jobs j USING(version_id)
            WHERE d.kb_id=%s AND v.filename=%s LIMIT 1
        """,
            (kb_id, filename),
        ).fetchone()
        if existing:
            return existing
        row = _enqueue(
            conn, user_id, kb_id, filename, content, "演示资料", date(2000, 1, 1), None
        )
        process_one(conn, row["job_id"], seed=True)
        _publish(conn, _get_job(conn, job_id=row["job_id"], lock=True))
        return {**row, "status": "active"}


class RequestId(BaseModel):
    request_id: str = Field(min_length=1, max_length=160)


class JobRequest(RequestId):
    expected_attempt: int = Field(ge=1)


class JobMutation(JobRequest):
    expected_revision: int = Field(ge=1)


class Category(RequestId):
    category: str = Field(min_length=1, max_length=60)
    expected_revision: int = Field(ge=1)


class DeleteRequest(RequestId):
    expected_revision: int = Field(ge=1)
    preview_id: str


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    knowledge_base_ids: list[str] | None = None
    mode: Literal["keyword", "vector", "hybrid"] = "hybrid"
    limit: int = Field(default=5, ge=1, le=50)
    rerank: bool = True


def _lock_scope(conn, *, exclusive=False):
    # Content visibility changes serialize with the answer publication check.
    lock = " FOR UPDATE" if exclusive else " FOR SHARE"
    return conn.execute(
        "SELECT version FROM policy_state WHERE id=1" + lock
    ).fetchone()["version"]


def _category(value):
    if not value.strip() or re.search(r"[\x00-\x1f]", value):
        raise HTTPException(422, "请填写有效分类。")
    try:
        check_sensitive(value)
    except ParseError as exc:
        raise HTTPException(422, str(exc)) from None
    return value.strip()


@router.post("/knowledge-bases/{kb_id}/documents", status_code=202)
def upload_document(
    kb_id: str,
    file: UploadFile,
    request_id: Annotated[str, Form()],
    user: Actor,
    category: Annotated[str, Form(max_length=60)] = "未分类",
    document_id: Annotated[str | None, Form()] = None,
    effective_from: Annotated[date | None, Form()] = None,
    effective_to: Annotated[date | None, Form()] = None,
):
    actor = user["user_id"]
    name = file.filename or ""
    data = file.file.read(MAX_UPLOAD + 1)
    try:
        check_file(name, data)
    except ParseError as exc:
        raise HTTPException(422, str(exc)) from None
    with db() as conn:
        _lock_scope(conn)
        _require(conn, actor, kb_id, "manage")
        args = {
            "kb_id": kb_id,
            "document_id": document_id,
            "category": category,
            "filename": name,
            "from": effective_from,
            "to": effective_to,
            "digest": hashlib.sha256(data).hexdigest(),
        }
        previous = begin_op(conn, actor, "document_upload", request_id, args)
        if previous is not None:
            return previous
        audit(conn, actor, "document_upload", document_id or kb_id)
        result = _enqueue(
            conn,
            actor,
            kb_id,
            name,
            data,
            _category(category),
            effective_from or today(),
            effective_to,
            document_id,
        )
        return finish_op(conn, actor, "document_upload", request_id, result)


def _status(row, active_id):
    if row["status"] != "published":
        return row["status"]
    if row["version_id"] == active_id:
        return "active"
    if row["effective_from"] > today():
        return "scheduled"
    if row["effective_to"] and row["effective_to"] <= today():
        return "expired"
    return "replaced"


def _documents(conn, actor, kb_id, document_id=None):
    _require(conn, actor, kb_id)
    manage = allowed(conn, actor, kb_id, "manage")
    active = {
        v["document_id"]: v["version_id"]
        for v in visible_versions(conn, actor, [kb_id])
    }
    rows = conn.execute(
        """
        SELECT d.document_id,d.kb_id,d.title,d.category,d.revision,d.created_at,
               latest.version_id,latest.version_no,latest.filename,latest.status,
               latest.effective_from,latest.effective_to
        FROM documents d JOIN LATERAL (
            SELECT v.*,j.status FROM document_versions v JOIN ingest_jobs j USING(version_id)
            WHERE v.document_id=d.document_id AND (%s OR v.version_id=ANY(%s))
            ORDER BY v.version_no DESC LIMIT 1
        ) latest ON true WHERE d.deleted_at IS NULL AND d.kb_id=%s
        AND (%s::text IS NULL OR d.document_id=%s) ORDER BY d.created_at DESC,d.document_id
    """,
        (manage, list(active.values()), kb_id, document_id, document_id),
    ).fetchall()
    for row in rows:
        row["active_version_id"] = active.get(row["document_id"])
        row["status"] = _status(row, row["active_version_id"])
        row["latest_version_id"] = row.pop("version_id")
    return rows


@router.get("/knowledge-bases/{kb_id}/documents")
def list_documents(kb_id: str, user: Actor):
    with db() as conn:
        _lock_scope(conn)
        rows = _documents(conn, user["user_id"], kb_id)
        return {"items": rows, "total": len(rows)}


@router.get("/documents/{document_id}")
def get_document(document_id: str, user: Actor):
    with db() as conn:
        _lock_scope(conn)
        doc = _document(conn, document_id)
        rows = _documents(conn, user["user_id"], doc["kb_id"], document_id)
        if not rows:
            _not_found()
        return rows[0]


@router.patch("/documents/{document_id}")
def update_category(document_id: str, body: Category, user: Actor):
    actor = user["user_id"]
    with db() as conn:
        _lock_scope(conn)
        doc = _document(conn, document_id, lock=True)
        _require(conn, actor, doc["kb_id"], "manage")
        op = "document_category"
        previous = begin_op(
            conn,
            actor,
            op,
            body.request_id,
            {"document_id": document_id, **body.model_dump()},
        )
        if previous is not None:
            return previous
        if doc["revision"] != body.expected_revision:
            _conflict()
        result = conn.execute(
            """
            UPDATE documents SET category=%s,revision=revision+1 WHERE document_id=%s
            RETURNING document_id,category,revision
        """,
            (_category(body.category), document_id),
        ).fetchone()
        audit(conn, actor, op, document_id)
        return finish_op(conn, actor, op, body.request_id, result)


@router.get("/documents/{document_id}/versions")
def list_versions(document_id: str, user: Actor):
    actor = user["user_id"]
    with db() as conn:
        _lock_scope(conn)
        doc = _document(conn, document_id)
        _require(conn, actor, doc["kb_id"])
        manage = allowed(conn, actor, doc["kb_id"], "manage")
        active = next(
            (
                v["version_id"]
                for v in visible_versions(conn, actor, [doc["kb_id"]])
                if v["document_id"] == document_id
            ),
            None,
        )
        if not active and not manage:
            _not_found()
        rows = conn.execute(
            """
            SELECT v.document_id,v.version_id,v.version_no,v.filename,v.created_at,
                   v.effective_from,v.effective_to,v.published_at,j.status,j.job_id,j.attempt,j.revision,
                   (SELECT count(*) FROM chunks c WHERE c.version_id=v.version_id) AS chunk_count
            FROM document_versions v JOIN ingest_jobs j USING(version_id)
            WHERE v.document_id=%s AND (%s OR v.version_id=%s) ORDER BY v.version_no DESC
        """,
            (document_id, manage, active),
        ).fetchall()
        for row in rows:
            row["status"] = _status(row, active)
            if not manage:
                row.pop("job_id")
                row.pop("attempt")
        return {"items": rows}


def _read_version(conn, actor, version_id, *, download=False):
    _lock_scope(conn)
    job = _get_job(conn, version_id=version_id, lock=True)
    _require(conn, actor, job["kb_id"])
    if download:
        _require(conn, actor, job["kb_id"], "download")
    if job["status"] not in {"ready_for_publish", "published"}:
        _not_found()
    if not allowed(conn, actor, job["kb_id"], "manage") and not any(
        v["version_id"] == version_id
        for v in visible_versions(conn, actor, [job["kb_id"]])
    ):
        _not_found()
    audit(
        conn, actor, "original_download" if download else "version_preview", version_id
    )
    return job


@router.get("/versions/{version_id}/preview")
def preview_version(version_id: str, user: Actor):
    with db() as conn:
        job = _read_version(conn, user["user_id"], version_id)
        rows = conn.execute(
            """
            SELECT chunk_id,ordinal,locator,text,requires_review,
                   coalesce(export_scope,'version') AS scope_id
            FROM chunks WHERE version_id=%s ORDER BY ordinal
        """,
            (version_id,),
        ).fetchall()
        return {"version_id": version_id, "filename": job["filename"], "chunks": rows}


def _reviewable(conn, actor, version_id, *, writing=False):
    _lock_scope(conn, exclusive=writing)
    job = _get_job(conn, version_id=version_id, lock=writing)
    for action in ("read", "publish", "manage"):
        _require(conn, actor, job["kb_id"], action)
    if job["status"] != "published":
        _conflict("请先发布版本，再审核外发范围。")
    return job


@router.get("/versions/{version_id}/export-policy")
def export_review(version_id: str, user: Actor):
    with db() as conn:
        job = _reviewable(conn, user["user_id"], version_id)
        return export_policy.snapshot(conn, job)


@router.put("/versions/{version_id}/export-policy")
def update_export_review(version_id: str, body: export_policy.Decision, user: Actor):
    actor, op = user["user_id"], "export_policy"
    with db() as conn:
        job = _reviewable(conn, actor, version_id, writing=True)
        previous = begin_op(
            conn,
            actor,
            op,
            body.request_id,
            {"version_id": version_id, **body.model_dump()},
        )
        if previous is not None:
            return previous
        result = export_policy.apply(conn, actor, job, body)
        return finish_op(conn, actor, op, body.request_id, result)


@router.get("/versions/{version_id}/download")
def download_version(version_id: str, user: Actor):
    with db() as conn:
        job = _read_version(conn, user["user_id"], version_id, download=True)
        try:
            content = _original(job)
        except (ParseError, OSError):
            _conflict("原件不可用或已变更，已停止下载。")
        return Response(
            content,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''"
                + quote(job["filename"], safe=""),
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )


@router.get("/knowledge-bases/{kb_id}/jobs")
def list_jobs(kb_id: str, user: Actor):
    with db() as conn:
        _lock_scope(conn)
        _require(conn, user["user_id"], kb_id, "manage")
        rows = conn.execute(
            _JOB + " AND d.kb_id=%s ORDER BY j.created_at DESC", (kb_id,)
        ).fetchall()
        return {"items": [_safe_job(row) for row in rows], "total": len(rows)}


@router.get("/jobs/{job_id}")
def get_job(job_id: str, user: Actor):
    with db() as conn:
        _lock_scope(conn)
        cleanup = conn.execute(
            """
            SELECT c.cleanup_id AS job_id,d.kb_id,d.document_id,c.status,c.updated_at
            FROM document_cleanups c JOIN documents d USING(document_id) WHERE cleanup_id=%s
        """,
            (job_id,),
        ).fetchone()
        if cleanup:
            _require(conn, user["user_id"], cleanup["kb_id"], "delete")
            return {
                **cleanup,
                "stage": "cleanup",
                "progress": 100 if cleanup["status"] == "cleared" else 0,
            }
        job = _get_job(conn, job_id=job_id)
        _require(conn, user["user_id"], job["kb_id"], "manage")
        return _safe_job(job)


@router.post("/jobs/{job_id}/{action}")
def change_job(
    job_id: str, action: Literal["cancel", "retry"], body: JobMutation, user: Actor
):
    actor, op = user["user_id"], "job_" + action
    with db() as conn:
        _lock_scope(conn)
        job = _get_job(conn, job_id=job_id, lock=True)
        _require(conn, actor, job["kb_id"], "manage")
        previous = begin_op(
            conn, actor, op, body.request_id, {"job_id": job_id, **body.model_dump()}
        )
        if previous is not None:
            return previous
        if (job["attempt"], job["revision"]) != (
            body.expected_attempt,
            body.expected_revision,
        ):
            _conflict()
        if action == "cancel" and job["status"] in {
            "queued",
            "processing",
            "ready_for_publish",
        }:
            _transition(conn, job_id, "cancelled", "cancelled", 0)
            conn.execute("DELETE FROM chunks WHERE version_id=%s", (job["version_id"],))
            conn.execute("DELETE FROM index_builds WHERE job_id=%s", (job_id,))
        elif action == "retry" and job["status"] == "failed":
            conn.execute(
                """
                UPDATE ingest_jobs SET status='queued',stage='queued',progress=0,actor_id=%s,
                    error=NULL,attempt=attempt+1,revision=revision+1,updated_at=now() WHERE job_id=%s
            """,
                (actor, job_id),
            )
        else:
            _conflict()
        conn.execute(
            "UPDATE documents SET revision=revision+1 WHERE document_id=%s",
            (job["document_id"],),
        )
        audit(conn, actor, op, job_id)
        result = _safe_job(_get_job(conn, job_id=job_id))
        return finish_op(conn, actor, op, body.request_id, result)


@router.post("/versions/{version_id}/publish")
def publish_version(version_id: str, body: JobMutation, user: Actor):
    actor, op = user["user_id"], "version_publish"
    with db() as conn:
        _lock_scope(conn, exclusive=True)
        job = _get_job(conn, version_id=version_id, lock=True)
        _require(conn, actor, job["kb_id"], "publish")
        _require(conn, actor, job["kb_id"])
        previous = begin_op(
            conn,
            actor,
            op,
            body.request_id,
            {"version_id": version_id, **body.model_dump()},
        )
        if previous is not None:
            return previous
        if (body.expected_attempt, body.expected_revision) != (
            job["attempt"],
            job["revision"],
        ):
            _conflict()
        _require(conn, job["actor_id"], job["kb_id"], "manage")
        try:
            result = _publish(conn, job)
        except (ParseError, OSError):
            _conflict("原件不可用或已变更，已停止发布。")
        conn.execute("UPDATE policy_state SET version=version+1 WHERE id=1")
        audit(conn, actor, op, version_id)
        return finish_op(conn, actor, op, body.request_id, result)


@router.post("/documents/{document_id}/deletion-preview")
def deletion_preview(document_id: str, body: RequestId, user: Actor):
    actor, op = user["user_id"], "deletion_preview"
    with db() as conn:
        scope = _lock_scope(conn)
        doc = _document(conn, document_id, lock=True)
        _require(conn, actor, doc["kb_id"], "delete")
        previous = begin_op(
            conn, actor, op, body.request_id, {"document_id": document_id}
        )
        if previous is not None:
            return previous
        counts = conn.execute(
            """
            SELECT count(DISTINCT v.version_id) AS version_count,count(c.chunk_id) AS chunk_count
            FROM document_versions v LEFT JOIN chunks c USING(version_id) WHERE v.document_id=%s
        """,
            (document_id,),
        ).fetchone()
        preview = conn.execute(
            """
            INSERT INTO doc_previews(preview_id,actor_id,document_id,revision,scope_revision,expires_at)
            VALUES (%s,%s,%s,%s,%s,clock_timestamp()+interval '5 minutes')
            RETURNING preview_id,document_id,revision,expires_at
        """,
            (uid(), actor, document_id, doc["revision"], scope),
        ).fetchone()
        return finish_op(conn, actor, op, body.request_id, {**preview, **counts})


@router.delete("/documents/{document_id}", status_code=202)
def delete_document(document_id: str, body: DeleteRequest, user: Actor):
    actor, op = user["user_id"], "document_delete"
    with db() as conn:
        scope = _lock_scope(conn, exclusive=True)
        doc = conn.execute(
            "SELECT * FROM documents WHERE document_id=%s FOR UPDATE", (document_id,)
        ).fetchone()
        if not doc:
            _not_found()
        _require(conn, actor, doc["kb_id"], "delete")
        previous = begin_op(
            conn,
            actor,
            op,
            body.request_id,
            {"document_id": document_id, **body.model_dump()},
        )
        if previous is not None:
            return previous
        if doc["deleted_at"]:
            _not_found()
        valid = conn.execute(
            """
            SELECT 1 FROM doc_previews WHERE preview_id=%s AND document_id=%s AND actor_id=%s
            AND revision=%s AND scope_revision=%s AND expires_at>clock_timestamp()
        """,
            (body.preview_id, document_id, actor, body.expected_revision, scope),
        ).fetchone()
        if not valid or body.expected_revision != doc["revision"]:
            _conflict("删除范围或授权已变化，请重新预览。")
        audit(conn, actor, op, document_id)
        jobs = conn.execute(
            _JOB
            + """
            AND d.document_id=%s AND j.status IN ('queued','processing','ready_for_publish')
            FOR UPDATE OF j
        """,
            (document_id,),
        ).fetchall()
        for job in jobs:
            _transition(conn, job["job_id"], "cancelled", "cancelled", 0)
        conn.execute(
            "UPDATE documents SET deleted_at=now(),revision=revision+1 WHERE document_id=%s",
            (document_id,),
        )
        conn.execute("UPDATE policy_state SET version=version+1 WHERE id=1")
        cleanup_id = uid()
        conn.execute(
            "INSERT INTO document_cleanups(cleanup_id,document_id,status) VALUES (%s,%s,'blocked')",
            (cleanup_id, document_id),
        )
        result = {
            "document_id": document_id,
            "status": "blocked",
            "cleanup_id": cleanup_id,
            "job_id": cleanup_id,
        }
        return finish_op(conn, actor, op, body.request_id, result)


def cleanup_one(conn) -> bool:
    """Remove local copies after access is blocked. External retention is unverified."""
    with conn.transaction():
        row = conn.execute("""
            SELECT c.* FROM document_cleanups c JOIN documents d USING(document_id)
            WHERE d.deleted_at IS NOT NULL AND c.status='blocked'
            ORDER BY c.updated_at LIMIT 1 FOR UPDATE OF c SKIP LOCKED
        """).fetchone()
        if not row:
            return False
        doc_id, task_id = row["document_id"], row["cleanup_id"]
        conn.execute(
            "UPDATE document_cleanups SET status='cleaning' WHERE cleanup_id=%s",
            (task_id,),
        )
        try:
            with conn.transaction():
                originals = conn.execute(
                    """
                    SELECT storage_key,content_digest FROM document_versions WHERE document_id=%s
                """,
                    (doc_id,),
                ).fetchall()
                for item in originals:
                    path = _file(item["storage_key"])
                    if path.is_symlink():
                        raise ParseError("原件路径异常。")
                    if path.exists():
                        _original(item)
                        path.unlink()
                conn.execute(
                    "DELETE FROM version_releases WHERE document_id=%s", (doc_id,)
                )
                conn.execute(
                    """
                    DELETE FROM chunks c USING document_versions v
                    WHERE c.version_id=v.version_id AND v.document_id=%s
                """,
                    (doc_id,),
                )
                conn.execute(
                    """
                    DELETE FROM index_builds b USING document_versions v
                    WHERE b.version_id=v.version_id AND v.document_id=%s
                """,
                    (doc_id,),
                )
                conn.execute(
                    "UPDATE documents SET title='',category='' WHERE document_id=%s",
                    (doc_id,),
                )
                conn.execute(
                    "UPDATE document_versions SET filename='' WHERE document_id=%s",
                    (doc_id,),
                )
            result = "local_cleared"
        except (OSError, ValueError):
            result = "local_review"
        audit(conn, "worker", "cleanup", task_id, result)
        conn.execute(
            """
            UPDATE document_cleanups SET status='cleanup_pending',updated_at=now()
            WHERE cleanup_id=%s
        """,
            (task_id,),
        )
        return True


@router.post("/search")
def search_documents(body: SearchRequest, user: Actor):
    if not body.query.strip():
        raise HTTPException(422, "请输入检索内容。")
    with db() as conn:
        try:
            rows = search(
                conn,
                user["user_id"],
                body.query,
                body.knowledge_base_ids,
                body.limit,
                body.mode,
                body.rerank,
            )
        except ValueError:
            raise HTTPException(
                422, "输入过长或模型配置已变化，请核对后重试。"
            ) from None
        return {
            "items": rows,
            "reranker": rows[0]["reranker"] if rows and body.rerank else None,
            "embedding_profile": embedding_profile()
            if body.mode != "keyword"
            else None,
        }
