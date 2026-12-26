"""Per-scope receipts for explicitly deleted documents and read-only TTL inventory."""

import stat
from datetime import timedelta

import psycopg

from .db import audit


def initialize(c):
    # Historical jobs have no trustworthy per-copy evidence. Do not replay them.
    c.execute("""
        ALTER TABLE document_cleanups
            ADD COLUMN IF NOT EXISTS attempt int NOT NULL DEFAULT 1,
            ADD COLUMN IF NOT EXISTS revision bigint NOT NULL DEFAULT 1,
            ADD COLUMN IF NOT EXISTS local_status text NOT NULL DEFAULT 'unverified';
        CREATE TABLE IF NOT EXISTS cleanup_receipts(
            cleanup_id text REFERENCES document_cleanups,
            attempt int NOT NULL, scope text NOT NULL,
            state text NOT NULL CHECK(state IN ('cleared','failed','deferred','unverified')),
            reason text, checked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(cleanup_id,attempt,scope)
        );
    """)


_READ = """
    SELECT c.cleanup_id AS job_id,d.kb_id,d.document_id,c.status,c.local_status,
           c.attempt,c.revision,d.deleted_at AS created_at,c.updated_at
    FROM document_cleanups c JOIN documents d USING(document_id)
    WHERE d.deleted_at IS NOT NULL
"""


def _brief(row):
    return {
        **row,
        "stage": "cleanup",
        "progress": 100 if row["status"] == "cleared" else 0,
        "can_retry": row["status"] == "cleanup_pending"
        and row["local_status"] == "failed",
        "check_by": row["created_at"] + timedelta(hours=24),
        "title": "清理任务 · " + row["job_id"][:8],
    }


def jobs(c, kb_id):
    return [_brief(r) for r in c.execute(_READ + " AND d.kb_id=%s", (kb_id,))]


def job(c, job_id, *, lock=False):
    row = c.execute(
        _READ
        + " AND c.cleanup_id=%s"
        + (" FOR UPDATE OF c" if lock else " FOR SHARE OF c"),
        (job_id,),
    ).fetchone()
    return _brief(row) if row else None


def detail(c, row):
    receipts = c.execute(
        """SELECT attempt,scope,state,reason,checked_at FROM cleanup_receipts
           WHERE cleanup_id=%s ORDER BY attempt DESC, checked_at, scope""",
        (row["job_id"],),
    ).fetchall()
    return {**row, "receipts": receipts}


def _originals(c, doc, file_path, read_original):
    # A missing mount must not be interpreted as a successful deletion.
    for row in c.execute(
        "SELECT storage_key,content_digest FROM document_versions WHERE document_id=%s",
        (doc,),
    ):
        path = file_path(row["storage_key"])
        if not path.parent.is_dir():
            raise OSError
        try:
            initial = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(initial.st_mode):
            raise ValueError
        read_original(row)
        # Reading can advance atime, so compare identity and data fields only.
        now = path.lstat()
        if (now.st_dev, now.st_ino, now.st_size, now.st_mtime_ns, now.st_mode) != (
            initial.st_dev,
            initial.st_ino,
            initial.st_size,
            initial.st_mtime_ns,
            initial.st_mode,
        ):
            raise ValueError
        path.unlink()
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise OSError


def _derived(c, doc):
    # The source link is kept as an opaque tombstone. A missing document source
    # must still hide the claim even if its second (tool) receipt remains valid.
    c.execute(
        """
        WITH impacted AS (
            SELECT DISTINCT cl.claim_id,cl.turn_id FROM claims cl JOIN claim_sources s USING(claim_id)
            JOIN chunks h ON h.chunk_id=s.chunk_id JOIN document_versions v USING(version_id)
            WHERE v.document_id=%s
        ), redacted AS (
            UPDATE claims SET value='{}'::jsonb WHERE claim_id IN (SELECT claim_id FROM impacted)
        ), locations AS (
            UPDATE claim_sources SET locator=NULL WHERE claim_id IN (SELECT claim_id FROM impacted)
        ), fields AS (
            UPDATE draft_fields SET value=NULL WHERE source_claim_id IN (SELECT claim_id FROM impacted)
        ), memory AS (
            DELETE FROM summaries WHERE turn_id IN (SELECT turn_id FROM impacted)
        )
        DELETE FROM generated_summaries WHERE publication_id IN (
            SELECT publication_id FROM publications WHERE turn_id IN (SELECT turn_id FROM impacted)
        )
    """,
        (doc,),
    )


def _metadata(c, doc):
    c.execute("UPDATE documents SET title='',category='' WHERE document_id=%s", (doc,))
    c.execute("UPDATE document_versions SET filename='' WHERE document_id=%s", (doc,))


def _releases(c, doc):
    c.execute("DELETE FROM version_releases WHERE document_id=%s", (doc,))


def _chunks(c, doc):
    c.execute(
        """DELETE FROM chunks c USING document_versions v
           WHERE c.version_id=v.version_id AND v.document_id=%s""",
        (doc,),
    )


def _indexes(c, doc):
    c.execute(
        """DELETE FROM index_builds b USING document_versions v
           WHERE b.version_id=v.version_id AND v.document_id=%s""",
        (doc,),
    )


def _record(c, row, scope, state, reason=None):
    c.execute(
        """INSERT INTO cleanup_receipts(cleanup_id,attempt,scope,state,reason)
           VALUES (%s,%s,%s,%s,%s)""",
        (row["cleanup_id"], row["attempt"], scope, state, reason),
    )


def cleanup_one(c, file_path, read_original):
    """Process one approved deletion; no age-based deletion is scheduled here."""
    with c.transaction():
        row = c.execute("""
            SELECT c.* FROM document_cleanups c JOIN documents d USING(document_id)
            WHERE d.deleted_at IS NOT NULL AND c.status='blocked' AND c.local_status='queued'
            ORDER BY c.updated_at LIMIT 1 FOR UPDATE OF c SKIP LOCKED
        """).fetchone()
        if not row:
            return False
        task, doc = row["cleanup_id"], row["document_id"]
        failed = set()
        steps = (
            (
                "originals",
                lambda conn, d: _originals(conn, d, file_path, read_original),
                (),
            ),
            ("derived", _derived, ()),
            ("releases", _releases, ()),
            ("chunks", _chunks, ("derived",)),
            ("indexes", _indexes, ("chunks", "releases")),
            ("metadata", _metadata, ()),
        )
        for scope, fn, requires in steps:
            if failed.intersection(requires):
                failed.add(scope)
                _record(c, row, scope, "deferred", "dependency")
                continue
            try:
                with c.transaction():
                    fn(c, doc)
            except (OSError, ValueError, psycopg.Error) as exc:
                failed.add(scope)
                reason = (
                    "database"
                    if isinstance(exc, psycopg.Error)
                    else ("file_mismatch" if isinstance(exc, ValueError) else "storage")
                )
                _record(c, row, scope, "failed", reason)
            else:
                _record(c, row, scope, "cleared")
        for scope in ("feedback_evaluation", "backup", "provider"):
            _record(c, row, scope, "unverified", "needs_receipt")
        audit(
            c, "worker", "cleanup", task, "local_review" if failed else "local_cleared"
        )
        c.execute(
            """
            UPDATE document_cleanups SET status='cleanup_pending',local_status=%s,
                revision=revision+1,updated_at=clock_timestamp() WHERE cleanup_id=%s
        """,
            ("failed" if failed else "cleared", task),
        )
        return True


# Inventory queries never project identifiers or source values. They are fixed
# statements. No date, table or predicate is supplied by the HTTP client.
INVENTORY = {
    "ingest": (
        "解析失败或取消",
        24,
        """SELECT j.job_id FROM ingest_jobs j JOIN document_versions v USING(version_id)
        JOIN documents d USING(document_id) WHERE d.deleted_at IS NULL
        AND j.status IN ('failed','cancelled') AND v.published_at IS NULL
        AND j.updated_at<=now()-interval '24 hours'""",
    ),
    "historical_versions": (
        "停用历史版",
        720,
        """SELECT v.version_id FROM document_versions v JOIN documents d USING(document_id)
        WHERE v.published_at IS NOT NULL AND d.deleted_at IS NULL AND
        least(v.effective_to::timestamp AT TIME ZONE 'Asia/Shanghai',
              (SELECT min(greatest(n.published_at,n.effective_from::timestamp AT TIME ZONE 'Asia/Shanghai'))
               FROM document_versions n WHERE n.document_id=v.document_id AND n.published_at IS NOT NULL
                 AND (n.effective_from,n.version_no) > (v.effective_from,v.version_no)))
          <= now()-interval '30 days'""",
    ),
    "sessions": (
        "会话",
        720,
        "SELECT session_id FROM sessions WHERE updated_at<=now()-interval '30 days'",
    ),
    "summaries": (
        "会话摘要",
        720,
        """SELECT s.session_id FROM summaries s JOIN messages m USING(turn_id)
           WHERE m.origin='assistant' AND m.created_at<=now()-interval '30 days'""",
    ),
    "drafts": (
        "草稿",
        720,
        "SELECT draft_id FROM drafts WHERE edited_at<=now()-interval '30 days'",
    ),
    "reports": (
        "已发布报表",
        720,
        """SELECT cl.claim_id FROM claims cl JOIN publication_claims pc USING(claim_id)
        JOIN messages m USING(publication_id)
        WHERE cl.claim_key='report' AND m.origin='assistant' AND m.created_at<=now()-interval '30 days'""",
    ),
    "traces": (
        "已结束追踪",
        720,
        """SELECT tr.trace_id FROM traces tr JOIN turns t USING(turn_id)
        WHERE t.state NOT IN ('queued','running','reviewing') AND
        t.created_at+tr.duration_ms*interval '1 millisecond'<=now()-interval '30 days'""",
    ),
    "feedback": (
        "反馈",
        720,
        "SELECT feedback_id FROM feedback WHERE created_at<=now()-interval '30 days'",
    ),
    "snapshots": (
        "评测快照",
        720,
        """SELECT run_id FROM evaluation_runs WHERE finished_at<=now()-interval '30 days'""",
    ),
    "audit": (
        "脱敏审计",
        2160,
        "SELECT event_id FROM audit_events WHERE created_at<=now()-interval '90 days'",
    ),
    "aggregates": (
        "评测汇总",
        2160,
        """SELECT run_id FROM evaluation_runs WHERE finished_at<=now()-interval '90 days'""",
    ),
}


def preview(c):
    items = []
    for key, (name, hours, query) in INVENTORY.items():
        count = c.execute(
            "SELECT count(*) n FROM (" + query + ") candidates"
        ).fetchone()["n"]
        items.append({"scope": key, "name": name, "hours": hours, "due": count})
    items.append({"scope": "backup", "name": "备份", "hours": 168, "due": None})
    state = c.execute("""
        SELECT now() AS observed_at,
          count(*) FILTER(WHERE local_status='failed') AS failed,
          count(*) FILTER(WHERE local_status='unverified') AS legacy,
          count(*) FILTER(WHERE local_status<>'cleared'
            AND d.deleted_at<=now()-interval '24 hours') AS overdue,
          count(*) FILTER(WHERE c.status='cleanup_pending') AS unconfirmed
        FROM document_cleanups c JOIN documents d USING(document_id)
    """).fetchone()
    return dict(**state, items=items, read_only=True)
