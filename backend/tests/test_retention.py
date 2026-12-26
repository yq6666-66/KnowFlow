"""Cleanup and retention contract. Only runs in the local test_turns scratch schema."""

import json
from uuid import uuid4

import test_turns
from test_turns import ask

from knowflow import knowledge, retention
from knowflow.db import db

api = test_turns.api


def login(a, actor):
    a.post("auth/login", json={"user_id": actor}).raise_for_status()


def remove(a, doc_id):
    path = f"documents/{doc_id}"
    preview = (
        a.post(path + "/deletion-preview", json={"request_id": str(uuid4())})
        .raise_for_status()
        .json()
    )
    return (
        a.request(
            "DELETE",
            path,
            json={
                "request_id": str(uuid4()),
                "preview_id": preview["preview_id"],
                "expected_revision": preview["revision"],
            },
        )
        .raise_for_status()
        .json()["job_id"]
    )


def document(suffix=".xlsx"):
    with db() as c:
        return c.execute(
            """SELECT v.document_id,v.storage_key,v.filename FROM document_versions v
               JOIN documents d USING(document_id)
               WHERE d.kb_id='travel' AND d.deleted_at IS NULL AND v.filename LIKE %s""",
            ("%" + suffix,),
        ).fetchone()


def test_cleanup_scopes_retry_and_revoked_access(api, tmp_path, monkeypatch):
    a, _ = api
    login(a, "maintainer")
    row = document()
    path = tmp_path / row["storage_key"]
    job_id = remove(a, row["document_id"])
    job = "jobs/" + job_id
    retry = job + "/retry"
    assert a.get(job).json()["local_status"] == "queued"
    data = path.read_bytes()
    path.write_bytes(b"changed test fixture")
    with db() as c:
        assert knowledge.cleanup_one(c)
        assert not knowledge.cleanup_one(c)
        assert (
            c.execute(
                "SELECT count(*) n FROM chunks JOIN document_versions USING(version_id) WHERE document_id=%s",
                (row["document_id"],),
            ).fetchone()["n"]
            == 0
        )
    assert path.read_bytes() == b"changed test fixture"
    failed = a.get(job).json()
    assert failed["status"] == "cleanup_pending" and failed["local_status"] == "failed"
    assert failed["can_retry"] and len(failed["receipts"]) == 9
    assert (
        next(r for r in failed["receipts"] if r["scope"] == "originals")["reason"]
        == "file_mismatch"
    )
    assert row["filename"] not in json.dumps(failed, ensure_ascii=False)
    assert row["storage_key"] not in str(failed)
    body = {
        "request_id": "retry-clearing",
        "expected_revision": failed["revision"],
        "expected_attempt": failed["attempt"],
    }
    assert a.post(retry, json=dict(body, expected_revision=1)).status_code == 409
    assert a.post(job + "/cancel", json=body).status_code == 409
    listing = "knowledge-bases/travel/jobs"
    assert any(x["job_id"] == job_id for x in a.get(listing).json()["items"])
    with db() as c:
        c.execute(
            "INSERT INTO access_rules VALUES('temp-deny','travel','user','maintainer','delete','deny')"
        )
    assert a.get(job).status_code == 404 and a.post(retry, json=body).status_code == 404
    assert not any(x["job_id"] == job_id for x in a.get(listing).json()["items"])
    with db() as c:
        c.execute("DELETE FROM access_rules WHERE rule_id='temp-deny'")
    login(a, "employee")
    assert a.get(job).status_code == 404 and a.post(retry, json=body).status_code == 404
    login(a, "maintainer")
    path.write_bytes(data)
    monkeypatch.setenv("KF_AUDIT_OFF", "1")
    attempt = a.post(retry, json=body).raise_for_status().json()
    assert attempt["attempt"] == 2
    assert a.post(retry, json=body).json() == attempt
    with db() as c:
        assert knowledge.cleanup_one(c)
    done = a.get(job).json()
    assert not path.exists() and done["local_status"] == "cleared"
    assert not done["can_retry"] and done["status"] == "cleanup_pending"
    assert len(done["receipts"]) == 18
    assert {
        x["scope"]
        for x in done["receipts"]
        if x["attempt"] == 2 and x["state"] == "unverified"
    } == {"backup", "provider", "feedback_evaluation"}
    assert a.post(retry, json=dict(body, request_id="again")).status_code == 409


def test_partial_cleaner_failure_preserves_links_until_retry(api, monkeypatch):
    a, _ = api
    out = ask(api, "下周去上海出差，住宿标准是多少，需提前申请吗？请起草申请。")
    draft = out["draft"]["draft_id"]
    limit = next(cl for cl in out["claims"] if cl["claim_key"] == "limit")
    login(a, "maintainer")
    doc = document()
    job_id = remove(a, doc["document_id"])
    job = "jobs/" + job_id
    with monkeypatch.context() as mp:

        def unavailable(*_):
            raise OSError("this internal detail must never be shown")

        mp.setattr(retention, "_derived", unavailable)
        with db() as c:
            assert knowledge.cleanup_one(c)
    bad = a.get(job).json()
    assert "this internal" not in str(bad)
    assert {r["scope"] for r in bad["receipts"] if r["state"] == "deferred"} == {
        "chunks",
        "indexes",
    }
    login(a, "employee")
    assert "600 元" not in a.get("turns/" + out["turn_id"]).text
    login(a, "maintainer")
    a.post(
        job + "/retry",
        json={
            "request_id": "retry",
            "expected_revision": bad["revision"],
            "expected_attempt": 1,
        },
    ).raise_for_status()
    with db() as c:
        assert knowledge.cleanup_one(c)
        assert (
            c.execute(
                "SELECT value FROM claims WHERE claim_id=%s", (limit["claim_id"],)
            ).fetchone()["value"]
            == {}
        )
        assert not c.execute(
            "SELECT * FROM summaries WHERE turn_id=%s", (out["turn_id"],)
        ).fetchone()
        assert (
            c.execute(
                "SELECT value FROM draft_fields WHERE draft_id=%s AND field_key='limit'",
                (draft,),
            ).fetchone()["value"]
            is None
        )
    login(a, "employee")
    refreshed = a.get("turns/" + out["turn_id"]).raise_for_status().json()
    assert refreshed["state"] == "partial" and "600 元" not in str(refreshed)
    assert any(cl["claim_key"] == "notice" for cl in refreshed["claims"])


def test_admin_preview_is_read_only_and_preserves_unknown(api):
    a, sid = api
    endpoint = "retention/preview"
    assert a.get(endpoint).status_code == 403
    login(a, "admin")
    with db() as c:
        c.execute(
            "UPDATE sessions SET updated_at=now()-interval '30 days',title='confidential title' WHERE session_id=%s",
            (sid,),
        )
        c.execute(
            "INSERT INTO audit_events(event_id,action,created_at) VALUES ('expired','unit',now()-interval '90 days')"
        )
        c.execute(
            "INSERT INTO audit_events(event_id,action,created_at) VALUES ('fresh','unit',now()-interval '89 days')"
        )
    for _ in range(2):
        response = a.get(endpoint).raise_for_status()
        assert "confidential title" not in response.text and sid not in response.text
        assert response.json()["read_only"]
        counts = {r["scope"]: r["due"] for r in response.json()["items"]}
        assert counts["sessions"] == 1 and counts["audit"] == 1
        assert counts["backup"] is None
    with db() as c:
        assert (
            c.execute(
                "SELECT title FROM sessions WHERE session_id=%s", (sid,)
            ).fetchone()["title"]
            == "confidential title"
        )
        assert (
            c.execute(
                "SELECT count(*) n FROM audit_events WHERE action='unit'"
            ).fetchone()["n"]
            == 2
        )
