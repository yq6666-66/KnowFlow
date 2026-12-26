"""Frozen annotations, append-only observations and request recovery for evaluations."""

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from ..db import account, allowed, audit, digest
from .benchmark import REVISION, benchmark

_SCHEMA = """
CREATE TABLE IF NOT EXISTS datasets(
    dataset_id text PRIMARY KEY, name text NOT NULL, purpose text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS dataset_versions(
    dataset_revision text PRIMARY KEY, dataset_id text NOT NULL REFERENCES datasets,
    version int NOT NULL, cases jsonb NOT NULL, content_digest text NOT NULL,
    frozen_at timestamptz NOT NULL DEFAULT now(), UNIQUE(dataset_id, version)
);
CREATE TABLE IF NOT EXISTS evaluation_runs(
    run_id text PRIMARY KEY, comparison_id text NOT NULL, position int NOT NULL,
    dataset_revision text NOT NULL REFERENCES dataset_versions, experiment text NOT NULL,
    variant text NOT NULL, actor_id text NOT NULL REFERENCES users, config_snapshot jsonb NOT NULL,
    status text NOT NULL, reason text, case_count int NOT NULL, completed int NOT NULL DEFAULT 0,
    summary jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz, updated_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
    UNIQUE(comparison_id,position)
);
CREATE INDEX IF NOT EXISTS eval_runs_actor ON evaluation_runs(actor_id,created_at DESC);
CREATE TABLE IF NOT EXISTS case_results(
    run_id text REFERENCES evaluation_runs, case_id text, scored_turn int NOT NULL,
    result jsonb NOT NULL, PRIMARY KEY(run_id,case_id)
);
CREATE TABLE IF NOT EXISTS case_reviews(
    run_id text, case_id text, review_revision int, actor_id text NOT NULL REFERENCES users,
    verdict text NOT NULL, reason text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(run_id,case_id,review_revision),
    FOREIGN KEY(run_id,case_id) REFERENCES case_results
);
CREATE TABLE IF NOT EXISTS feedback(
    feedback_id text PRIMARY KEY, actor_id text NOT NULL REFERENCES users,
    message_id text NOT NULL REFERENCES messages, rating text NOT NULL, correction text,
    status text NOT NULL DEFAULT 'pending', dataset_revision text REFERENCES dataset_versions,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS feedback_reviews(
    review_id text PRIMARY KEY, feedback_id text NOT NULL REFERENCES feedback,
    actor_id text NOT NULL REFERENCES users, decision text NOT NULL, reason text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS retest_links(
    feedback_id text NOT NULL REFERENCES feedback, case_id text NOT NULL,
    original_run_id text REFERENCES evaluation_runs, new_run_id text PRIMARY KEY REFERENCES evaluation_runs,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS evaluation_operations(
    actor_id text REFERENCES users, operation text, request_id text, target text NOT NULL,
    args_digest text NOT NULL, result jsonb, created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(actor_id,operation,request_id)
);
"""


def init_evaluations(conn):
    conn.execute(_SCHEMA)
    conn.execute("""
        INSERT INTO datasets(dataset_id,name,purpose)
        VALUES ('kf-core','企业知识与工具 · 合成 48 题','benchmark') ON CONFLICT DO NOTHING
    """)
    cases = benchmark()
    conn.execute(
        """
        INSERT INTO dataset_versions(dataset_revision,dataset_id,version,cases,content_digest)
        VALUES (%s,'kf-core',1,%s,%s) ON CONFLICT DO NOTHING
    """,
        (REVISION, Jsonb(cases), digest(cases)),
    )
    # A process stopped mid-run cannot certify the unobserved cases.
    conn.execute("""
        UPDATE evaluation_runs SET status='failed',finished_at=now(),reason='任务中断，未测部分缺证。'
        WHERE status IN ('queued','running') AND updated_at < now()-interval '30 minutes'
    """)
    conn.execute(
        "UPDATE feedback SET correction=NULL WHERE correction IS NOT NULL AND created_at<now()-interval '30 days'"
    )


def invisible():
    raise HTTPException(404, "对象不可见或已失效。")


def evaluator(conn, actor):
    return "evaluate" in account(conn, actor)["permissions"] and allowed(
        conn, actor, "eval"
    )


def feedback_visible(conn, actor, message_id):
    from ..chat import visible_message

    if "feedback" not in account(conn, actor)["permissions"]:
        return False
    row = conn.execute(
        """
        SELECT m.message_id FROM messages m JOIN sessions s USING(session_id)
        WHERE m.message_id=%s AND s.owner_id=%s AND m.publication_id IS NOT NULL
    """,
        (message_id, actor),
    ).fetchone()
    return bool(row and visible_message(conn, actor, message_id))


def lookup_request(conn, user_id, operation, request_id):
    row = conn.execute(
        """
        SELECT target,result,created_at FROM evaluation_operations
        WHERE actor_id=%s AND operation=%s AND request_id=%s
    """,
        (user_id, operation, request_id),
    ).fetchone()
    if not row:
        return None
    if operation == "feedback":
        if not feedback_visible(conn, user_id, row["target"]):
            return None
    elif not evaluator(conn, user_id):
        return None
    result = row["result"]
    if result and result.get("run_id"):
        run = conn.execute(
            "SELECT status,config_snapshot FROM evaluation_runs WHERE run_id=%s",
            (result["run_id"],),
        ).fetchone()
        if not run or not all(
            allowed(conn, user_id, kb) for kb in run["config_snapshot"]["kb_ids"]
        ):
            return None
        result = dict(result, status=run["status"])
    return {
        "status": "completed" if result else "accepted",
        "operation": operation,
        "request_id": request_id,
        "result": result,
        "created_at": row["created_at"],
    }


def begin(conn, actor, operation, target, body):
    key = (actor, operation, body.request_id)
    # Default values of new model-only options must not invalidate old run IDs.
    fingerprint = digest(
        [target, body.model_dump(exclude_defaults=operation == "evaluation_run")]
    )
    created = conn.execute(
        """
        INSERT INTO evaluation_operations(actor_id,operation,request_id,target,args_digest)
        VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING request_id
    """,
        (*key, target, fingerprint),
    ).fetchone()
    if created:
        return None
    existing = lookup_request(conn, *key)
    if not existing:
        invisible()
    stored = conn.execute(
        """
        SELECT args_digest FROM evaluation_operations
        WHERE actor_id=%s AND operation=%s AND request_id=%s
    """,
        key,
    ).fetchone()
    if stored["args_digest"] != fingerprint or existing["result"] is None:
        raise HTTPException(409, "请求号已用于不同输入或原操作尚未完成。")
    return existing["result"]


def finish(conn, actor, operation, body, result):
    row = conn.execute(
        """
        UPDATE evaluation_operations SET result=%s
        WHERE actor_id=%s AND operation=%s AND request_id=%s RETURNING target
    """,
        (Jsonb(result), actor, operation, body.request_id),
    ).fetchone()
    audit(conn, actor, operation, row["target"])
    return result
