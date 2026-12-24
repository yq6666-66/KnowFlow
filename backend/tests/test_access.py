"""Local control-plane API checks. The fixture owns a fresh, disposable schema."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import sql

from knowflow.db import db, init_core
from knowflow.evaluations import init_evaluations
from knowflow.management import init_configs, router


@pytest.fixture
def app(monkeypatch):
    if os.getenv("KF_EVAL_TEST_DB") != "1":
        pytest.skip("Requires a local pgvector test instance")
    schema = "test_access_" + uuid4().hex
    with db() as conn:
        assert conn.info.host in ("127.0.0.1", "localhost", "::1")
        assert conn.execute(
            "SELECT 1 FROM pg_extension WHERE extname='vector'"
        ).fetchone()
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    try:
        monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema},public")
        with db() as conn:
            assert (
                conn.execute("SELECT current_schema() AS name").fetchone()["name"]
                == schema
            )
            init_core(conn)
            init_configs(conn)
            init_evaluations(conn)
        server = FastAPI()
        server.include_router(router)
        yield server
    finally:
        with db() as conn:
            conn.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
            )


def login(client, role):
    response = client.post("/auth/login", json={"user_id": role})
    assert response.status_code == 200 and response.json()["user_id"] == role
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    return client.cookies["kf_session"]


def scope(client):
    result = client.get("/knowledge-bases")
    assert result.status_code == 200
    return {r["kb_id"]: r["actions"] for r in result.json()["items"]}


def test_switching_roles_revokes_old_cookies_and_rejects_foreign_actions(app):
    with TestClient(app) as browser, TestClient(app) as stale:
        assert browser.get("/me").status_code == 401
        token = login(browser, "admin")
        assert browser.get("/access/rules").status_code == 200
        assert scope(browser) == {}
        stale.cookies.set("kf_session", token)
        assert stale.get("/me").json()["user_id"] == "admin"
        second = login(browser, "employee")
        assert stale.get("/access/rules").status_code == 401
        assert set(scope(browser)) == {"travel", "hr", "it"}
        for route in ("/access/rules", "/connections", "/prompts/review/versions"):
            assert browser.get(route).status_code == 403
        assert (
            browser.post(
                "/knowledge-bases", json={"request_id": "r", "name": "越权"}
            ).status_code
            == 403
        )
        stale.cookies.set("kf_session", second)
        assert stale.get("/me").json()["user_id"] == "employee"
        assert browser.post("/auth/logout").status_code == 200
        assert stale.get("/me").status_code == 401
        assert browser.get("/me").status_code == 401
        login(browser, "restricted")
        assert scope(browser) == {"it": ["read"]}
        login(browser, "evaluator")
        assert "eval" in scope(browser)
        assert browser.get("/access/rules").status_code == 403


def preview(client, request_id, *, subject_type="department", effect="remove"):
    response = client.post(
        "/access/previews",
        json={
            "request_id": request_id,
            "kb_id": "travel",
            "subject_type": subject_type,
            "subject_id": "employee",
            "action": "read",
            "effect": effect,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def apply(client, item, request_id):
    return client.post(
        "/access/changes",
        json={
            "request_id": request_id,
            "preview_id": item["preview_id"],
            "scope_revision": item["scope_revision"],
        },
    )


def test_preview_is_read_only_then_fails_closed_on_scope_change(app):
    with TestClient(app) as admin, TestClient(app) as employee:
        login(admin, "admin")
        login(employee, "employee")
        planned = preview(admin, "a")
        stale = preview(admin, "b")
        assert planned == preview(admin, "a")
        assert (planned["before"], planned["after"], planned["affected_users"]) == (
            1,
            0,
            1,
        )
        assert "travel" in scope(employee)
        assert apply(employee, planned, "p1").status_code == 403
        response = apply(admin, planned, "change")
        assert response.status_code == 200
        change = response.json()
        assert apply(admin, planned, "change").json() == change
        assert "travel" not in scope(employee)
        assert apply(admin, planned, "other").status_code == 409
        assert apply(admin, stale, "stale").status_code == 409
        assert apply(admin, stale, "change").status_code == 409
        assert admin.get("/access/changes/" + change["change_id"]).json() == change
        assert employee.get("/access/changes/" + change["change_id"]).status_code == 403
        query = "/requests/change?operation=access_change"
        assert employee.get(query).status_code == 404
        assert admin.get(query).json()["result"]["change_id"] == change["change_id"]
        grant = preview(admin, "grant", subject_type="user", effect="allow")
        assert (grant["before"], grant["after"]) == (0, 1)
        assert apply(admin, grant, "grant-directly").status_code == 200
        assert scope(employee)["travel"] == ["read"]
        with db() as conn:
            conn.execute(
                "INSERT INTO access_rules VALUES('deny','travel','department','employee','read','deny')"
            )
        assert "travel" not in scope(employee)


def test_overlapping_rights_expiration_and_audit_failure(app, monkeypatch):
    with TestClient(app) as admin, TestClient(app) as employee:
        login(admin, "admin")
        login(employee, "employee")
        direct = preview(admin, "direct", subject_type="user", effect="allow")
        assert direct["affected_users"] == 0
        assert apply(admin, direct, "new").status_code == 200
        planned = preview(admin, "remove-dept")
        assert planned["affected_users"] == 0
        assert apply(admin, planned, "remove").status_code == 200
        assert "travel" in scope(employee)
        pending = preview(admin, "expire", subject_type="user")
        with db() as conn:
            conn.execute(
                "UPDATE access_previews SET expires_at=now()-interval '1 minute' WHERE preview_id=%s",
                (pending["preview_id"],),
            )
        assert apply(admin, pending, "expired").status_code == 409
        assert "travel" in scope(employee)
        revoke = preview(admin, "revoke", subject_type="user")
        restore = preview(admin, "restore", effect="allow")
        monkeypatch.setenv("KF_AUDIT_OFF", "1")
        assert apply(admin, restore, "grant-off").status_code == 503
        assert apply(admin, revoke, "revoke-off").status_code == 200
        assert "travel" not in scope(employee)
        with db() as conn:
            assert not conn.execute(
                "SELECT 1 FROM operation_requests WHERE request_id='grant-off'"
            ).fetchone()


def test_concurrent_activation_preserves_single_winner_and_version_history(app):
    with TestClient(app) as admin, TestClient(app) as second:
        login(admin, "admin")
        login(second, "admin")
        versions = "/prompts/review/versions"
        initial = admin.get(versions).json()["items"]
        assert len(initial) == 1 and initial[0]["active"]
        assert (
            admin.post(
                versions,
                json={
                    "request_id": "bad",
                    "parent_version": 1,
                    "content": "https://example.invalid/",
                },
            ).status_code
            == 422
        )
        for v in (2, 3):
            body = {
                "request_id": f"v{v}",
                "parent_version": 1,
                "content": f"审核员候选稿 {v}",
            }
            stored = admin.post(versions, json=body)
            assert stored.status_code == 200 and stored.json()["version"] == v
            assert stored.json() == admin.post(versions, json=body).json()
            assert (
                admin.post(versions, json=dict(body, content="改写")).status_code == 409
            )
        endpoint = "/prompts/review/activate"
        gate = Barrier(2)

        def compete(client, version):
            gate.wait(timeout=10)
            return client.post(
                endpoint,
                json={
                    "request_id": f"activate{version}",
                    "expected_version": 1,
                    "version": version,
                },
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(compete, admin, 2)
            other = pool.submit(compete, second, 3)
            results = [first.result(timeout=20), other.result(timeout=20)]
        assert sorted(r.status_code for r in results) == [200, 409]
        winner = next(r.json()["version"] for r in results if r.status_code == 200)
        snapshot = admin.get(versions).json()["items"]
        assert [r["version"] for r in snapshot if r["active"]] == [winner]
        rollback = admin.post(
            endpoint,
            json={"request_id": "rollback", "expected_version": winner, "version": 1},
        )
        assert rollback.status_code == 200
        history = admin.get(versions).json()["items"]
        assert len(history) == 3 and [r for r in history if r["active"]] == initial
