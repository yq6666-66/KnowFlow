"""Opt in with KF_EVAL_TEST_DB=1 on the local PostgreSQL + pgvector dev instance."""

import os
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import sql

from knowflow.cases import supplemental_documents
from knowflow.db import current_user, db, init_core
from knowflow.evaluations import init_evaluations, lookup_request, router
from knowflow.knowledge import init_knowledge, seed_document


@pytest.fixture
def api(monkeypatch, tmp_path):
    if os.getenv("KF_EVAL_TEST_DB") != "1":
        pytest.skip("Requires a local pgvector test instance")
    with db() as c:
        assert c.info.host in ("127.0.0.1", "localhost", "::1")
        assert c.execute("SELECT 1 FROM pg_extension WHERE extname='vector'").fetchone()
        schema = "test_eval_" + uuid4().hex
        c.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    try:
        monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema},public")
        monkeypatch.setenv("KF_FILES", str(tmp_path))
        if os.getenv("KF_EVAL_TEST_MODELS") != "1":
            monkeypatch.setenv("KF_MODELS", str(tmp_path))
        with db() as c:
            assert (
                c.execute("SELECT current_schema() AS name").fetchone()["name"]
                == schema
            )
            init_core(c)
            init_knowledge(c)
            init_evaluations(c)
            init_evaluations(c)
            for doc in supplemental_documents():
                seed_document(
                    c, doc["kb_id"], doc["filename"], doc["data"], "evaluator"
                )
        app = FastAPI()
        actor = {"user_id": "evaluator"}
        app.dependency_overrides[current_user] = lambda: actor
        app.include_router(router)
        with TestClient(app) as client:
            yield client, actor
    finally:
        with db() as c:
            c.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_retrieval_arms_recovery_and_append_only_reviews(api):
    client, actor = api
    assert client.get("/datasets").json()["items"][0]["case_count"] == 48
    revision = client.get("/datasets/kf-core/versions").json()["items"][0][
        "dataset_revision"
    ]
    body = {
        "request_id": "start",
        "experiment": "retrieval",
        "dataset_revision": revision,
    }
    response = client.post("/evaluations/runs", json=body)
    assert response.status_code == 202, response.text
    refs = response.json()
    replay = client.post("/evaluations/runs", json=body).json()
    assert replay["run_id"] == refs["run_id"]
    assert (
        client.post(
            "/evaluations/runs", json=dict(body, experiment="models")
        ).status_code
        == 409
    )
    comparison = client.get("/evaluations/comparisons/" + refs["comparison_id"]).json()
    assert [r["variant"] for r in comparison["runs"]] == ["keyword", "vector", "hybrid"]
    assert comparison["runs"][-1]["status"] == "completed", comparison["runs"][-1][
        "reason"
    ]
    assert comparison["paired"]["matched"] == 40
    for row in comparison["runs"]:
        assert row["completed"] == 48
        summary = row["summary"]
        assert summary["metrics"]["recall_at_5"]["denominator"] == 40
        assert summary["metrics"]["answer_accuracy"]["value"] is None
        assert summary["metrics"]["leakage"]["value"] is None
        assert summary["timed"] == 40
    with db() as conn:
        assert (
            lookup_request(conn, "evaluator", "evaluation_run", "start")["result"][
                "status"
            ]
            == "completed"
        )
        assert lookup_request(conn, "employee", "evaluation_run", "start") is None
    path = "/evaluations/runs/" + refs["run_id"] + "/cases"
    items = client.get(path, params={"limit": 2}).json()
    assert items["next_cursor"] == "2" and items["total"] == 48
    report = client.get(path + "/TR22").json()
    assert report["expected_mcp_calls"][0]["arguments"] == {
        "as_of": comparison["runs"][-1]["config_snapshot"]["as_of"],
        "start": "2026-01-01",
        "end": "2026-04-01",
    }
    path += "/TR18"
    first = client.get(path).json()
    assert first["ranking"]["total"] == 2 and len(first["hits"]) <= 5
    decision = {
        "request_id": "review",
        "expected_review_revision": 0,
        "verdict": "pending",
        "reason": "保留",
    }
    assert client.post(path + "/reviews", json=decision).status_code == 201
    assert (
        client.post(
            path + "/reviews", json=dict(decision, request_id="other")
        ).status_code
        == 409
    )
    later = client.get(path).json()
    assert later["ranking"] == first["ranking"] and len(later["reviews"]) == 1
    assert (
        client.post(
            "/evaluations/runs", json=dict(body, request_id="b", experiment="models")
        ).status_code
        == 202
    )
    assert client.get("/evaluations/runs?status=unverified").json()["total"] == 2
    for user in ("admin", "employee", "restricted"):
        actor["user_id"] = user
        assert client.get(path).status_code == 403
    actor["user_id"] = "evaluator"
    with db() as conn:
        conn.execute("DELETE FROM access_rules WHERE kb_id='eval'")
    assert client.get(path).status_code == 403


def test_immutable_dataset_and_same_candidate_pool(api):
    client, _ = api
    dataset = client.post(
        "/datasets", json={"request_id": "create", "name": "自定义检索"}
    ).json()
    sample = {"question": "客户端5.4消息延迟怎么办？", "evidence": "刷新消息订阅"}
    data = {"request_id": "freeze", "cases": [sample]}
    assert client.post("/datasets/kf-core/versions", json=data).status_code == 409
    frozen = client.post(
        "/datasets/" + dataset["dataset_id"] + "/versions", json=data
    ).json()
    request = {
        "request_id": "launch",
        "dataset_revision": frozen["dataset_revision"],
        "experiment": "rerank",
    }
    result = client.post("/evaluations/runs", json=request).json()
    comparison = client.get(
        "/evaluations/comparisons/" + result["comparison_id"]
    ).json()
    assert comparison["paired"]["expected"] == 1
    run = comparison["runs"][1]
    if run["config_snapshot"]["reranker_profile"] == "rrf-only":
        assert comparison["paired"]["delta"] is None
        assert run["summary"]["degraded"] == 1
    elif os.getenv("KF_EVAL_TEST_MODELS") == "1":
        assert comparison["paired"]["matched"] == 1
        assert comparison["paired"]["mean_rerank_ms"] > 0
        assert run["summary"]["degraded"] == 0
    missing = dict(sample, question="缺失的政策是什么？", evidence="不存在的原文标注")
    next_frozen = client.post(
        "/datasets/" + dataset["dataset_id"] + "/versions",
        json={"request_id": "missing", "cases": [missing]},
    ).json()
    trial = client.post(
        "/evaluations/runs",
        json=dict(
            request,
            request_id="retry",
            dataset_revision=next_frozen["dataset_revision"],
        ),
    ).json()
    incomplete = client.get("/evaluations/runs/" + trial["run_id"]).json()
    assert incomplete["status"] == "unverified"
    assert incomplete["summary"]["metrics"]["recall_at_5"]["value"] is None
    assert incomplete["summary"]["metrics"]["recall_at_5"]["missing"] == 1
    assert (
        client.get("/datasets/kf-core/versions").json()["items"][0]["case_count"] == 48
    )


def test_only_visible_feedback_can_create_an_isolated_retest(api):
    client, actor = api
    with db() as c:
        seed_document(
            c, "it", "使用说明.md", "客户端升级时请先退出。".encode(), "maintainer"
        )
        c.execute("""
            INSERT INTO sessions(session_id,owner_id) VALUES ('s','employee');
            INSERT INTO turns(turn_id,session_id,state) VALUES ('t','s','published');
            INSERT INTO turn_revisions(turn_id,revision,params)
                VALUES ('t',1,'{"plan":{"as_of":"2026-12-01"},"demo":true}');
            INSERT INTO traces(trace_id,turn_id) VALUES ('trace','t');
            INSERT INTO publications(publication_id,turn_id,revision) VALUES ('p','t',1);
            INSERT INTO claims(claim_id,turn_id,revision,claim_key,value)
                VALUES ('claim','t',1,'note','{"text":"请先退出"}');
            INSERT INTO publication_claims(publication_id,claim_id) VALUES ('p','claim');
            INSERT INTO claim_sources(source_id,claim_id,chunk_id)
                SELECT 'ref','claim',c.chunk_id FROM chunks c JOIN document_versions v USING(version_id)
                JOIN documents d USING(document_id) WHERE d.kb_id='it' LIMIT 1;
            INSERT INTO messages(message_id,session_id,turn_id,origin,publication_id)
                VALUES ('m','s','t','assistant','p'),('q','s','t','user',NULL)
        """)
    body = {
        "request_id": "submit",
        "rating": "correction",
        "correction": "电话 13812345678，版本有误",
    }
    assert client.post("/messages/m/feedback", json=body).status_code == 404
    actor["user_id"] = "employee"
    assert client.post("/messages/q/feedback", json=body).status_code == 404
    submitted = client.post("/messages/m/feedback", json=body).json()
    assert client.get("/feedback").status_code == 403
    actor["user_id"] = "evaluator"
    path = "/feedback/" + submitted["feedback_id"]
    for denied in ("employee", "evaluator"):
        with db() as c:
            c.execute(
                "INSERT INTO access_rules VALUES('hold','it','user',%s,'read','deny')",
                (denied,),
            )
        assert client.get("/feedback").json()["total"] == 0
        with db() as c:
            c.execute("DELETE FROM access_rules WHERE rule_id='hold'")
    correction = client.get("/feedback").json()["items"][0]["correction"]
    assert "13812345678" not in correction and "版本有误" in correction
    assert (
        client.post(path + "/retests", json={"request_id": "early"}).status_code == 409
    )
    decision = {
        "request_id": "approve",
        "decision": "adopted",
        "reason": "人工建议",
        "question": "更换到5.4之后，消息延迟怎么办？",
        "evidence": "刷新消息订阅",
    }
    approval = client.post(path + "/review", json=decision).json()
    assert approval["dataset_id"] != "kf-core" and approval["case_count"] == 1
    first = client.post(path + "/retests", json={"request_id": "first"}).json()
    repeat = client.post(path + "/retests", json={"request_id": "first"}).json()
    second = client.post(path + "/retests", json={"request_id": "second"}).json()
    assert first["run_id"] == repeat["run_id"] != second["run_id"]
    with db() as c:
        row = c.execute(
            "SELECT original_run_id FROM retest_links WHERE new_run_id=%s",
            (second["run_id"],),
        ).fetchone()
        assert row["original_run_id"] == first["run_id"]
    assert (
        client.get("/datasets/kf-core/versions").json()["items"][0]["case_count"] == 48
    )
