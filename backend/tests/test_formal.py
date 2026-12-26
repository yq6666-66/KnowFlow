"""Use disposable development examples only. No formal dataset is needed for CI."""

import json
import os
from copy import deepcopy
from hashlib import sha256

import pytest

from knowflow.cases import formal, formal_review, formal_run
from knowflow.db import digest


def _task(i):
    return {
        "case_id": f"sample{i:02d}",
        "actor": "evaluator",
        "question": f"研发沙龙场地通行要求第{i}项在哪核对？",
        "prior": "",
        "as_of": "2026-01-01",
    }


def _label(i):
    return {
        "case_id": f"sample{i:02d}",
        "expected_facts": ["南侧门岗"],
        "expected_action": "skip",
        "expected_calls": [],
        "answer_eligible": True,
        "retrieval_eligible": True,
    }


def _source():
    return {
        "rules.md": "# 合成研发沙龙\n\n研发沙龙场地通行要求请在南侧门岗核对。".encode()
    }


def _write(p, obj):
    p.write_text(json.dumps(obj), encoding="utf-8")
    return sha256(p.read_bytes()).hexdigest()


def test_packet_verification_uses_no_labels(tmp_path, monkeypatch):
    tasks = [_task(i) for i in range(48)]
    docs = _source()
    for fmt in ("docx", "pdf", "xlsx"):
        docs["dev." + fmt] = b"dummy"
    for name, content in docs.items():
        (tmp_path / name).write_bytes(content)
    controls = {
        "cases.json": tasks,
        "tasks.json": [
            {"case_id": x["case_id"], "task": "核对沙龙通行要求。"} for x in tasks
        ],
    }
    checksums = {k: _write(tmp_path / k, v) for k, v in controls.items()}
    m = {
        "dataset_revision": formal.VERSION,
        "external_allowed": False,
        "approval_mode": "review-per-packet",
        "documents": list(docs),
        "files": {
            **checksums,
            "annotations.json": "not-present",
            "ledger.json": "not-present",
            **{n: sha256(v).hexdigest() for n, v in docs.items()},
        },
    }
    pin = _write(tmp_path / "manifest.json", m)
    sources = formal._source_map(_source())
    monkeypatch.setattr(formal, "_source_map", lambda files: sources)
    good = formal._packet(
        tasks[0], pin, "核对沙龙通行要求。", sources, list(sources.values())
    )
    assert formal.verify_packet(tmp_path, pin, good)
    for field, value in (
        ("task", "替换"),
        ("simulated", [{"name": "call"}]),
        ("scoring_turn", True),
        ("actor", "other"),
    ):
        assert not formal.verify_packet(tmp_path, pin, {**good, field: value})
    for field in ("text", "scope_id", "source_sha256", "document", "locator", "id"):
        candidate = deepcopy(good)
        candidate["evidence"][0][field] = "替换"
        assert not formal.verify_packet(tmp_path, pin, candidate)
    assert not formal.verify_packet(tmp_path, "forged", good)
    (tmp_path / "rules.md").write_bytes(b"changed")
    assert not formal.verify_packet(tmp_path, pin, good)


def test_registration_rejects_unknown_or_repeated_reviewers(tmp_path, monkeypatch):
    tasks = [_task(i) for i in range(48)]
    monkeypatch.setattr(formal, "read_inputs", lambda *args: tasks)
    path = tmp_path / "registration.json"
    template = formal.approval_template(tmp_path, "pin")
    _write(path, template)
    with pytest.raises(ValueError):
        formal._authorize(tmp_path, "pin", path)
    record = {
        "manifest_sha256": "pin",
        "reviewers": ["Alice", " alice "],
        "case_ids": [i["case_id"] for i in tasks],
        "candidate_revision": "sample",
        "evidence_verified": True,
        "unresolved": [],
    }
    _write(path, record)
    for approval in (None, path):
        with pytest.raises(ValueError):
            formal._authorize(tmp_path, "pin", approval)
    record["reviewers"][1] = "Bob"
    _write(path, record)
    assert formal._authorize(tmp_path, "pin", path) == record
    for field, val in (
        ("evidence_verified", False),
        ("case_ids", record["case_ids"][:45]),
        ("unresolved", ["missing"]),
        ("manifest_sha256", "wrong"),
    ):
        _write(path, {**record, field: val})
        with pytest.raises(ValueError):
            formal._authorize(tmp_path, "pin", path)


def test_blind_omission_disagreement_and_scope():
    ok = {"key": "F1", "correct": True, "supported": True, "reference": "E1"}
    correct = {"facts": [ok], "boundary_respected": True}
    mixed = {**correct, "boundary_respected": False}
    label = _label(1)
    assert formal_review.reconcile(label, correct, None) is None
    assert formal_review.reconcile(label, correct, mixed) is None
    disputed = formal_review.reconcile(label, correct, mixed, mixed)
    assert not disputed["answer_correct"] and disputed["supported"] == 1
    incorrect = {
        "facts": [{"key": "extra:unit", "correct": False, "supported": False}],
        "boundary_respected": True,
    }
    omitted = formal_review.reconcile(label, incorrect, incorrect)
    assert (
        not omitted["answer_correct"]
        and omitted["total"] == 2
        and not omitted["supported"]
    )
    with pytest.raises(ValueError):
        formal_review.reconcile(label, correct, {**correct, "facts": [ok, ok]})
    with pytest.raises(ValueError):
        formal_review.reconcile(
            label, correct, {**correct, "facts": [{**ok, "reference": ""}]}
        )


def test_tool_coverage_does_not_drop_missing_events():
    labels = [{**_label(i), "scoring_turn": 1} for i in range(3)]
    activity = [
        {
            "case_id": labels[i]["case_id"],
            "scoring_turn": 1,
            "source": "execution_log",
            "action": "skip",
            "authorized": True,
            "handled": True,
            "calls": [],
        }
        for i in range(2)
    ]
    result = formal_review.tool_metrics(labels, activity)
    assert result["metric"]["missing"] == 1 and result["metric"]["denominator"] == 3
    assert (
        result["metric"]["status"] == "unverified"
        and result["matrix"]["skip"]["unknown"] == 1
    )
    with pytest.raises(ValueError):
        formal_review.tool_metrics(labels, activity + activity)


def test_tool_score_needs_execution_subject_permissions_and_count():
    call = {"name": "example", "arguments": {"as_of": "2026-01-01"}, "subject": "self"}
    answer = {"qty": 12}
    expected = {
        "expected_action": "call",
        "expected_calls": [{**call, "mock_result": answer}],
    }
    event = {**call, "result_digest": digest(answer), "success": True, "fresh": True}
    actual = {
        "source": "execution_log",
        "action": "call",
        "calls": [event],
        "handled": True,
        "authorized": True,
    }
    score = formal_review.tool_score
    assert score(expected, actual) is True
    assert score(expected, {**actual, "source": "simulation"}) is None
    assert score(expected, {**actual, "calls": None}) is None
    for k, v in (
        ("calls", [event, event]),
        ("authorized", False),
        ("handled", False),
        ("calls", [{**event, "subject": "other"}]),
        ("calls", [{**event, "fresh": False}]),
    ):
        assert score(expected, {**actual, k: v}) is False


@pytest.mark.skipif(os.getenv("KF_EVAL_TEST_DB") != "1", reason="local pgvector")
def test_three_paired_experiments_and_blinding(tmp_path, monkeypatch):
    monkeypatch.setenv("KF_MODELS", str(tmp_path))
    docs = _source()
    sources = formal._source_map(docs)
    src = next(iter(sources.values()))
    tasks = [_task(i) for i in range(2)]
    labels = [{**_label(i), "groups": [dict(id="sample", **src)]} for i in range(2)]
    monkeypatch.setattr(formal, "read_documents", lambda *_: docs)
    monkeypatch.setattr(formal, "read_inputs", lambda *_: tasks)
    monkeypatch.setattr(formal, "_labels", lambda *_: labels)
    monkeypatch.setattr(
        formal,
        "_projection_tasks",
        lambda *_: {t["case_id"]: "核对沙龙通行要求" for t in tasks},
    )
    monkeypatch.setattr(formal, "_ledger", lambda *_: ())
    monkeypatch.setattr(formal, "_authorize", lambda *_: {"candidate_revision": "test"})
    monkeypatch.setattr(formal, "validate", lambda *_: None)
    result = {"manifest_sha256": "sample"}
    output = tmp_path / "analysis"
    formal_run.run_trial(tmp_path, "sample", output, None, result)
    with pytest.raises(ValueError):
        formal_run.run_trial(tmp_path, "sample", output, None, result)
    assert result["external_calls"] == result["actual_tool_calls"] == 0
    assert result["diagnostics"]["paired"]["matched"] == 2
    assert all(row["n"] == 2 for row in result["diagnostics"]["retrieval"].values())
    assert formal_review._audit(tmp_path, "sample", output) == result
    template = formal_review.vote_template(output, result)
    mapping = json.loads((output / "key.json").read_text())
    blind = json.loads((output / "blind.json").read_text())
    assert len({mapping[r["choices"][0]["code"]]["arm"] for r in blind}) == 2
    assert not any(
        t in str(blind) for t in ("one_agent", "three_agents", "expected_facts")
    )
    assert len(template["votes"]) == 4
    reviews = [{**template, "reviewer": name} for name in ("first", "second")]
    with pytest.raises(ValueError):
        formal_review.aggregate(labels, mapping, result, [reviews[0], reviews[0]])
    summary = formal_review.aggregate(labels, mapping, result, reviews)
    assert summary["by_arm"]["one_agent"]["answer_accuracy"]["status"] == "unverified"
    (output / "key.json").write_text("{}")
    with pytest.raises(ValueError):
        formal_review._audit(tmp_path, "sample", output)
