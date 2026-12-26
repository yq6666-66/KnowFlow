"""Version-bound synthetic evidence approval. User read permission is checked separately."""

from typing import Literal

from fastapi import HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from .db import audit
from .retrieval import today


def initialize(conn):
    conn.execute("""
        ALTER TABLE chunks
            ADD COLUMN IF NOT EXISTS export_scope text,
            ADD COLUMN IF NOT EXISTS scope_label text,
            ADD COLUMN IF NOT EXISTS export_blocked boolean NOT NULL DEFAULT false;
        CREATE TABLE IF NOT EXISTS export_reviews(
            version_id text NOT NULL REFERENCES document_versions,
            revision bigint NOT NULL CHECK(revision>0),
            build_id text NOT NULL,
            content_digest text NOT NULL,
            synthetic boolean NOT NULL,
            purpose text NOT NULL CHECK(purpose='chat'),
            rules jsonb NOT NULL,
            reviewed_by text NOT NULL REFERENCES users,
            reviewed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(version_id,revision)
        )
    """)


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope_id: str = Field(min_length=1, max_length=80)
    model: Literal["deepseek-flash", "deepseek-v4-pro"]
    effect: Literal["allow", "deny"]


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_id: str = Field(min_length=1, max_length=160)
    expected_revision: int = Field(ge=0)
    synthetic: bool = False
    rules: list[Rule] = Field(max_length=20002)


# Rows from KF-001 lack parsed boundaries. They require a deliberate whole-version
# review, and even then no unverified or formula-derived value may leave.
_BLOCKED = """(c.requires_review OR c.export_blocked OR
    (c.export_scope IS NULL AND c.text LIKE '%%（公式缓存）%%'))"""
_ACTIVE = """v.published_at IS NOT NULL AND v.effective_from <= %(day)s
    AND (v.effective_to IS NULL OR v.effective_to > %(day)s)
    AND NOT EXISTS (
        SELECT 1 FROM document_versions successor
        WHERE successor.document_id=v.document_id AND successor.published_at IS NOT NULL
          AND successor.version_no>v.version_no AND successor.effective_from <= %(day)s
    )"""


def eligible(conn, chunk_id: str, model: str, as_of=None) -> bool:
    """Never grant on a stale release, unreviewed scope, or explicit denial."""
    row = conn.execute(
        f"""
        SELECT coalesce(c.export_scope,'version') scope_id, r.rules,
               r.synthetic, r.content_digest=v.content_digest AS same_content,
               r.build_id=c.build_id AS same_build
        FROM chunks c JOIN version_releases vr USING(version_id,build_id)
        JOIN document_versions v USING(version_id,document_id)
        JOIN documents d USING(document_id)
        JOIN export_reviews r ON r.version_id=c.version_id
        WHERE c.chunk_id=%(cid)s AND d.deleted_at IS NULL AND NOT {_BLOCKED}
          AND {_ACTIVE} AND v.effective_from <= %(start)s
        ORDER BY r.revision DESC LIMIT 1
        """,
        # A historical question must not revive a retired permission. Both
        # the requested date and today must be inside the same active release.
        {
            "cid": chunk_id,
            "day": max(today(), as_of or today()),
            "start": min(today(), as_of or today()),
        },
    ).fetchone()
    if (
        not row
        or not row["synthetic"]
        or not row["same_content"]
        or not row["same_build"]
    ):
        return False
    decisions = {
        rule["effect"]
        for rule in row["rules"]
        if rule["model"] == model and rule["scope_id"] in {"version", row["scope_id"]}
    }
    return decisions == {"allow"}


def snapshot(conn, job):
    version_id = job["version_id"]
    release = conn.execute(
        f"""SELECT vr.build_id, ({_ACTIVE}) AS active
        FROM document_versions v JOIN version_releases vr USING(version_id,document_id)
        WHERE version_id=%(vid)s""",
        {"day": today(), "vid": version_id},
    ).fetchone()
    if not release:
        raise HTTPException(409, "当前版本尚未完成发布。")
    latest = conn.execute(
        """SELECT revision, rules, reviewed_by, reviewed_at FROM export_reviews
        WHERE version_id=%s ORDER BY revision DESC LIMIT 1""",
        (version_id,),
    ).fetchone()
    groups = conn.execute(
        f"""SELECT coalesce(c.export_scope,'version') AS id, c.scope_label AS label,
        count(*) AS count, count(*) FILTER (WHERE {_BLOCKED}) AS blocked,
        bool_or(c.export_scope IS NULL) AS legacy,
        (array_agg(c.locator ORDER BY c.ordinal))[1] AS first_locator
        FROM chunks c WHERE c.build_id=%s GROUP BY c.export_scope,c.scope_label
        ORDER BY min(c.ordinal)""",
        (release["build_id"],),
    ).fetchall()
    scopes = [
        {
            "id": "version",
            "kind": "version",
            "label": "整个版本",
            "count": sum(g["count"] for g in groups),
            "blocked": sum(g["blocked"] for g in groups),
            "first_locator": None,
        }
    ]
    for group in groups:
        if group["id"] != "version":
            group["kind"] = group["id"].split(":")[0]
            scopes.append(group)
    return {
        "version_id": version_id,
        "scopes": scopes,
        "legacy": any(g["legacy"] for g in groups),
        **release,
        **(latest or {"revision": 0, "rules": []}),
    }


def apply(conn, actor, job, body):
    """Caller holds the policy and version locks, and verifies all three actions."""
    current = snapshot(conn, job)
    if current["revision"] != body.expected_revision:
        raise HTTPException(409, "外发范围已变化，请重新载入审核记录。")
    scopes = {s["id"]: s for s in current["scopes"]}
    seen = set()
    granting = False
    for rule in body.rules:
        key = (rule.scope_id, rule.model)
        if key in seen or rule.scope_id not in scopes:
            raise HTTPException(422, "审核项重复或不属于当前版本。")
        seen.add(key)
        if rule.effect == "allow":
            granting = True
            scope = scopes[rule.scope_id]
            if not body.synthetic or scope["count"] <= scope["blocked"]:
                raise HTTPException(422, "仅可核准已确认的合成资料，待核片段不能外发。")
    if granting and not current["active"]:
        raise HTTPException(409, "仅当前生效版本可以获得外发许可。")
    rules = [r.model_dump() for r in body.rules]
    revision = current["revision"] + 1
    vid = job["version_id"]
    conn.execute(
        """INSERT INTO export_reviews
        (version_id,revision,build_id,content_digest,synthetic,purpose,rules,reviewed_by)
        VALUES (%s,%s,%s,%s,%s,'chat',%s,%s)""",
        (
            vid,
            revision,
            current["build_id"],
            job["content_digest"],
            body.synthetic,
            Jsonb(rules),
            actor,
        ),
    )
    conn.execute("UPDATE policy_state SET version=version+1 WHERE id=1")
    audit(conn, actor, "export_policy" if granting else "revoke", f"{vid}:{revision}")
    return {"version_id": vid, "revision": revision, "rules": rules}
