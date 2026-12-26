"""Exercise the documented module entrypoint without a database, model, key or network."""

import json
import runpy
import sys
from contextlib import nullcontext
from hashlib import sha256
from unittest.mock import Mock

import httpx
import pytest

from knowflow import db as storage
from knowflow import deepseek
from knowflow.cases import formal, paired
from knowflow.db import digest


def _write(path, data):
    path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
    return sha256(path.read_bytes()).hexdigest()


def _prepare(root, monkeypatch):
    # Only the first fixture has a passage. No annotations or ledger exist.
    cases = [
        {
            "case_id": f"debug{i}",
            "question": f"local-only-{i}",
            "prior": "private-history",
            "actor": "evaluator",
            "as_of": "2026-01-01",
        }
        for i in range(48)
    ]
    tasks = [
        {"case_id": c["case_id"], "task": "核对合成沙龙的签到方式。"} for c in cases
    ]
    md = "debug.md"
    docs = {
        md: "# 沙龙\n\n沙龙在展台签到。".encode(),
        "x.docx": b"x",
        "x.pdf": b"x",
        "x.xlsx": b"x",
    }
    parse = formal.parse_document
    monkeypatch.setattr(
        formal, "parse_document", lambda n, b: parse(n, b) if n == md else []
    )
    manifest = {
        "dataset_revision": formal.VERSION,
        "external_allowed": False,
        "approval_mode": "review-per-packet",
        "documents": list(docs),
        "files": {
            **{name: _write(root / name, b) for name, b in docs.items()},
            "cases.json": _write(root / "cases.json", cases),
            "tasks.json": _write(root / "tasks.json", tasks),
            "annotations.json": "absent",
            "ledger.json": "absent",
        },
    }
    pin = _write(root / "manifest.json", manifest)
    approval = formal.approval_template(root, pin)
    approval.update(
        reviewers=["test-a", "test-b"],
        candidate_revision="dev-only",
        evidence_verified=True,
    )
    _write(root / "approval.json", approval)
    sources = formal._source_map(docs)
    packets = [
        formal._packet(
            c, pin, t["task"], sources, list(sources.values())[:1] if not i else []
        )
        for i, (c, t) in enumerate(zip(cases, tasks, strict=True))
    ]
    _write(root / "packets.json", packets)
    _write(
        root / "summary.json",
        {
            "manifest_sha256": pin,
            "approval_digest": digest(approval),
            "candidate_revision": "dev-only",
            "packets_digest": digest(packets),
        },
    )
    return pin


@pytest.mark.filterwarnings(
    "ignore:.*knowflow.cases.paired.*found in sys.modules:RuntimeWarning"
)
def test_review_to_paired_module_uses_canonical_gateway_permit(tmp_path, monkeypatch):
    pin = _prepare(tmp_path, monkeypatch)
    sent = []

    def provider(body, key):
        assert key == "offline"
        sent.append(body)
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "usage": {"prompt_tokens": 70, "completion_tokens": 10},
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {"generated_text": "展台签到", "citation_ids": ["E1"]}
                            )
                        },
                    }
                ],
            },
        )

    def block(*a, **kw):
        pytest.fail("No HTTP allowed")

    monkeypatch.setattr(httpx.Client, "send", block)
    monkeypatch.setattr(httpx.AsyncClient, "send", block)
    monkeypatch.setenv("KF_DEMO", "1")
    monkeypatch.delenv("KF_DRILL", raising=False)
    monkeypatch.delenv("KF_AUDIT_OFF", raising=False)
    for module in (storage, paired, deepseek):
        monkeypatch.setattr(module, "db", lambda: nullcontext(Mock()))
    for module in (storage, paired):
        monkeypatch.setattr(
            module, "account", lambda c, a: {"permissions": ["evaluate"]}
        )
        monkeypatch.setattr(module, "scope_revision", lambda c: 1)
    monkeypatch.setattr(deepseek, "revision", lambda c: 1)
    monkeypatch.setattr(deepseek, "audit", Mock())
    monkeypatch.setattr(deepseek, "_key", lambda: "offline")
    monkeypatch.setattr(deepseek, "_limit", lambda: 1000000)
    monkeypatch.setattr(deepseek, "_post", provider)
    monkeypatch.setattr(deepseek, "_reserve", lambda **kw: (kw["model"], "reserved"))
    sheet = tmp_path / "sheet.json"

    def cli(*args):
        argv = [
            "paired",
            tmp_path,
            pin,
            tmp_path / "packets.json",
            sheet,
            "--approval",
            tmp_path / "approval.json",
            *args,
        ]
        monkeypatch.setattr(sys, "argv", list(map(str, argv)))
        # Use -m semantics to catch a second Permit class accidentally created under __main__.
        runpy.run_module("knowflow.cases.paired", run_name="__main__", alter_sys=True)

    def probe(name):
        path = tmp_path / name
        cli("--results", path, "--confirm-paid")
        first, *others = [json.loads(line) for line in path.read_text().splitlines()]
        assert len(others) == 47 and all(r["status"] == "local_only" for r in others)
        return first

    cli()
    assert probe("empty.jsonl")["status"] == "not_approved" and not sent
    review = paired.read(sheet)
    review.update(
        reviewer="test-c",
        authorization_ref="offline-only",
        expires_at="2099-01-01T00:00:00Z",
    )
    review["cases"]["debug0"]["models"] = dict.fromkeys(deepseek.MODELS, True)
    _write(sheet, review)
    result = probe("approved.jsonl")
    assert result["paired"] and result["scoring_turn"] == 2, result
    assert tuple(body["model"] for body in sent) == deepseek.MODELS
    assert sent[0]["messages"] == sent[1]["messages"]
    assert all(
        t not in str(sent) for t in ("debug", "private-history", "local-only", pin)
    )
    (tmp_path / "debug.md").write_bytes(b"changed")
    assert probe("changed.jsonl")["status"] == "not_approved" and len(sent) == 2
