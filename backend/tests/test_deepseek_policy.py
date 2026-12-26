"""DeepSeek boundary tests. No external network or provider credentials required."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from psycopg import sql

from knowflow.cases.benchmark import REVISION, benchmark
from knowflow.cases.corpus import SOURCES
from knowflow.cases.runs import enqueue
from knowflow.cases.store import init_evaluations
from knowflow.db import db, init_core, scope_revision
from knowflow.knowledge import init_knowledge, seed_document

_SYNTHETIC_KEY = "sk-" + "0" * 32
_MODEL = "deepseek-flash"
_CANARY = "private-fixture-never-export"


@pytest.fixture
def gateway(monkeypatch, tmp_path):
    if os.getenv("KF_EVAL_TEST_DB") != "1":
        pytest.skip("Requires the local pgvector test instance")
    monkeypatch.setenv("KF_DEEPSEEK_ENABLED", "1")
    monkeypatch.setenv("KF_DEEPSEEK_BUDGET_CNY", "5")
    monkeypatch.setenv("DEEPSEEK_API_KEY", _SYNTHETIC_KEY)
    monkeypatch.setenv("KF_FILES", str(tmp_path))
    monkeypatch.setenv("KF_MODELS", str(tmp_path))

    def no_network(*args, **kwargs):
        pytest.fail("No HTTP request is allowed in a policy test")

    monkeypatch.setattr(httpx.Client, "send", no_network)
    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    from knowflow import deepseek

    monkeypatch.setattr(deepseek, "_post", no_network)
    schema = "test_deepseek_" + uuid4().hex
    with db() as c:
        assert c.info.host in {"127.0.0.1", "localhost", "::1"}
        assert c.execute("SELECT 1 FROM pg_extension WHERE extname='vector'").fetchone()
        c.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    try:
        monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema},public")
        with db() as c:
            assert c.execute("SELECT current_schema() n").fetchone()["n"] == schema
            init_core(c)
        yield deepseek
    finally:
        with db() as c:
            c.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def sample(gateway):
    """Create an authorized synthetic request with a real, versioned eval chunk."""
    cases = benchmark()
    case = next(row for row in cases if row["case_id"] == "HR06")
    with db() as c:
        init_knowledge(c)
        init_evaluations(c)
        contents = "HR06  " + SOURCES["Markdown"]["HR06"]
        seed_document(c, "eval", "专项支持手册.md", contents.encode(), "evaluator")
        chunk = c.execute("SELECT chunk_id,text FROM chunks").fetchone()
        runs = enqueue(c, "evaluator", REVISION, "models", cases, confirmed=True)
        run = next(iter(runs["run_ids"].values()))
        c.execute("UPDATE evaluation_runs SET status='running'")
        return {
            "actor": "evaluator",
            "model": _MODEL,
            "purpose": "evaluation",
            "request_id": f"{run}:HR06",
            "question": case["question"],
            "evidence": [{"id": "E1", **chunk}],
            "scope_revision": scope_revision(c),
        }


def test_duplicate_timeout_holds_budget_without_logging_secrets(
    gateway, sample, monkeypatch, caplog
):
    sent = []

    def slow_provider(body, key):
        assert key == _SYNTHETIC_KEY
        sent.append(body)
        raise httpx.ReadTimeout(_CANARY + key)

    monkeypatch.setattr(gateway, "_post", slow_provider)
    sample["evidence"][0].update(
        extra=_CANARY, owner_id="evaluator", key=_SYNTHETIC_KEY
    )
    first = gateway.generate(**sample)
    assert first["status"] != "ok" and not first.get("generated_text")
    after = gateway.status()
    assert 0 < after["reserved_cny"] <= 5
    replay = gateway.generate(**sample)
    assert replay["status"] != "ok"
    assert len(sent) == 1
    assert gateway.status()["reserved_cny"] == after["reserved_cny"]
    payload = json.dumps(sent[0], ensure_ascii=False)
    assert sample["question"] in payload and "HR06" in payload
    assert sample["request_id"] not in payload
    assert sample["evidence"][0]["chunk_id"] not in payload
    with db() as c:
        events = c.execute("SELECT * FROM audit_events").fetchall()
        attempts = c.execute("SELECT * FROM deepseek_attempts").fetchall()
        assert len(attempts) == 1
    exposed = str((events, attempts, first, replay, after, caplog.text, payload))
    assert _CANARY not in exposed and _SYNTHETIC_KEY not in exposed


def test_free_text_and_unapproved_material_never_reach_http(gateway, sample):
    original = sample["evidence"][0]
    for override in (
        {"question": sample["question"] + _CANARY},
        {"evidence": [{**original, "text": original["text"] + _CANARY}]},
        {"evidence": [{**original, "id": _CANARY}]},
        {"actor": "restricted"},
        {"model": "unapproved-model"},
    ):
        assert gateway.generate(**{**sample, **override})["status"] != "ok"
    assert gateway.status()["reserved_cny"] == 0


def test_revocation_after_reservation_prevents_dispatch(gateway, sample, monkeypatch):
    reserve = gateway._reserve
    held = []

    def reserve_then_revoke(*args, **kwargs):
        result = reserve(*args, **kwargs)
        assert result[0]
        held.append(result[0])
        with db() as c:
            c.execute("DELETE FROM access_rules WHERE kb_id='eval'")
            c.execute("UPDATE policy_state SET version=version+1")
        return result

    monkeypatch.setattr(gateway, "_reserve", reserve_then_revoke)
    assert gateway.generate(**sample)["status"] != "ok"
    assert len(held) == 1


def test_unwritable_audit_stops_dispatch(gateway, sample, monkeypatch):
    monkeypatch.setenv("KF_AUDIT_OFF", "1")
    assert gateway.generate(**sample)["status"] != "ok"
    assert gateway.status()["reserved_cny"] == 0


def test_concurrent_reservations_cannot_spend_the_last_slot_twice(gateway):
    with db() as c:
        version = scope_revision(c)

    def reserve(request_id):
        return gateway._reserve(
            actor="evaluator",
            model=_MODEL,
            purpose="evaluation",
            request_id=request_id,
            scope_revision=version,
            task_id=None,
            body={"model": _MODEL},
        )

    initial, _ = reserve("pending")
    assert initial
    with db() as c:
        # Simulate earlier unconfirmed spend, leaving exactly one Flash attempt.
        c.execute(
            "UPDATE deepseek_attempts SET reserved_micro=5000000-reserved_micro "
            "WHERE attempt_id=%s",
            (initial,),
        )
    start = Barrier(4)

    def compete(index):
        start.wait(timeout=5)
        return reserve(f"parallel-{index}")

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(compete, range(4)))
    assert sum(bool(ref) for ref, _ in results) == 1
    assert sum(state == "budget_exceeded" for _, state in results) == 3
    state = gateway.status()
    assert state["remaining_cny"] == 0 and state["reserved_cny"] == 5
    assert not state["enabled"]


@pytest.mark.parametrize("amount", ["0", "-1", "5.01", "NaN", "Infinity", "oops"])
def test_invalid_or_above_authorization_budget_blocks_all_sends(
    gateway, amount, monkeypatch
):
    monkeypatch.setenv("KF_DEEPSEEK_BUDGET_CNY", amount)
    assert not gateway.status()["enabled"]
    assert gateway.status()["remaining_cny"] == 0


def test_inflight_revocation_credits_usage_but_drops_the_answer(
    gateway, sample, monkeypatch
):
    def revoke_while_sending(body, key):
        with db() as c:
            c.execute("DELETE FROM access_rules WHERE kb_id='eval'")
            c.execute("UPDATE policy_state SET version=version+1")
        answer = json.dumps({"generated_text": _CANARY, "citation_ids": ["E1"]})
        return httpx.Response(
            200,
            json={
                "model": _MODEL,
                "usage": {"prompt_tokens": 120, "completion_tokens": 15},
                "choices": [{"finish_reason": "stop", "message": {"content": answer}}],
            },
        )

    monkeypatch.setattr(gateway, "_post", revoke_while_sending)
    result = gateway.generate(**sample)
    assert result["status"] == "access_changed"
    assert not result["generated_text"] and not result["citation_ids"]
    assert gateway.status()["estimated_cny"] == (120 * 2 + 15 * 8) / 1e6
    assert gateway.status()["reserved_cny"] == 0


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("consent", "false"),
        ("enabled", "false"),
        ("case_ids", "[]"),
        ("prompt_version", '"superseded"'),
        ("models", "{}"),
    ],
)
def test_run_scope_requires_consent_and_selected_case(gateway, sample, name, value):
    with db() as c:
        c.execute(
            "UPDATE evaluation_runs SET config_snapshot=jsonb_set("
            "config_snapshot,ARRAY['model_plan', %s],%s::jsonb)",
            (name, value),
        )
    assert gateway.generate(**sample)["status"] == "denied"
    assert gateway.status()["reserved_cny"] == 0


def test_provider_error_body_is_not_logged_or_returned(
    gateway, sample, monkeypatch, caplog
):
    def rate_limited(body, key):
        return httpx.Response(429, json={"error": {"message": key + _CANARY}})

    monkeypatch.setattr(gateway, "_post", rate_limited)
    result = gateway.generate(**sample)
    assert result["status"] == "rate_limited"
    assert not result["generated_text"] and not result["citation_ids"]
    assert result["cost_cny"] is None
    with db() as c:
        audit = c.execute("SELECT * FROM audit_events").fetchall()
        attempts = c.execute("SELECT * FROM deepseek_attempts").fetchall()
    exposed = str((result, audit, attempts, caplog.text))
    assert _CANARY not in exposed and _SYNTHETIC_KEY not in exposed
