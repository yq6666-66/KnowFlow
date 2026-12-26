"""Synthetic smoke fixtures only. Never read the offline holdout directory from CI."""

import json
import os
from hashlib import sha256

import pytest

from knowflow.cases import holdout, isolated
from knowflow.db import digest


def test_offline_manifest_refuses_mismatch_or_external_use(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text('{"external_allowed": true}', encoding="utf8")
    with pytest.raises(ValueError):
        holdout.verify(tmp_path, "invalid")
    with pytest.raises(ValueError):
        holdout.verify(tmp_path, sha256(path.read_bytes()).hexdigest())


def test_offline_runner_rejects_nonlocal_database_before_connecting(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://db.invalid/guard")
    monkeypatch.setattr(isolated, "db", lambda: pytest.fail("connection attempted"))
    with pytest.raises(ValueError), isolated._local_library({}):
        pytest.fail("non-local connection accepted")


@pytest.mark.skipif(os.getenv("KF_EVAL_TEST_DB") != "1", reason="local pgvector only")
def test_rank_runner_uses_rollback_schema_and_never_writes_input_to_reports(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("KF_MODELS", str(tmp_path))
    previous = os.getenv("KF_FILES")
    observed = []
    original = isolated.search

    def watch(conn, user, query, *args, **kwargs):
        observed.append(query)
        return original(conn, user, query, *args, **kwargs)

    monkeypatch.setattr(isolated, "search", watch)
    docs = {"复验.md": "会议接送安排在车站东侧。".encode()}
    inputs = [
        {
            "case_id": "q1",
            "question": "会议接送地点在哪里？",
            "as_of": "2026-09-01",
            "prior": "不参与检索的前文",
        }
    ]
    from knowflow.parsing import parse_document

    passage = next(iter(parse_document("复验.md", docs["复验.md"])))
    labels = [
        {
            "case_id": "q1",
            "groups": [
                {
                    "id": "e1",
                    "document": "复验.md",
                    "locator": passage.locator,
                    "text": passage.text,
                }
            ],
        }
    ]
    destination = tmp_path / "run-one"
    result = {"retrieval": 1}
    isolated.run(docs, inputs, labels, result, destination)
    assert os.getenv("KF_FILES") == previous
    assert observed == [inputs[0]["question"]] * 3
    content = (destination / "ranks.json").read_text(encoding="utf8")
    assert "会议接送" not in content and "不参与检索" not in content
    ranks = json.loads(content)
    assert len(ranks) == 4 and digest(ranks) == result["observations_digest"]
    assert ranks["hybrid"][0]["pool_digest"] == ranks["rerank"][0]["pool_digest"]
    assert result["diagnostics"]["rerank"]["fallback"] == 1
    with pytest.raises(FileExistsError):
        isolated.run(docs, inputs, labels, {}, destination)
    assert observed == [inputs[0]["question"]] * 3
