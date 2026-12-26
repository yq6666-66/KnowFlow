"""Offline checks using temporary development fixtures only."""

import json
import sys
from copy import deepcopy

import pytest
import test_formal_handoff

from knowflow.cases import formal, model_review, paired
from knowflow.db import digest
from knowflow.deepseek import MODELS


def _data(packets, pin):
    sheet = paired.template(packets, pin)
    sheet.update(
        reviewer="offline", authorization_ref="mock", expires_at="2025-02-01T00:00:00Z"
    )
    for case in sheet["cases"].values():
        case["models"] = dict.fromkeys(MODELS, True)
    rows = [
        {
            "case_id": p["case_id"],
            "scoring_turn": p["scoring_turn"],
            "digest": paired.signature(p),
            "sheet_digest": digest(sheet),
            "started_at": "2025-01-01T00:00:00Z",
            "status": "complete",
            "paired": True,
            "attempts": [
                {
                    "attempt_id": p["case_id"] + "-" + model,
                    "model": model,
                    "status": "ok",
                    "generated_text": "展台签到",
                    "citation_ids": ["E1"],
                }
                for model in MODELS
            ],
        }
        for p in packets
    ]
    return sheet, rows


def _lines(rows):
    return "\n".join(json.dumps(row) for row in rows).encode()


def _vote(correct=True):
    return {
        "boundary_respected": True,
        "facts": [
            {"key": "F1", "reference": "E1", "correct": correct, "supported": correct}
        ],
    }


def _labels(packets):
    return [
        {
            "case_id": p["case_id"],
            "answer_eligible": True,
            "retrieval_eligible": True,
            "expected_action": "skip",
            "expected_facts": ["签到"],
        }
        for p in packets
    ]


@pytest.fixture
def sample(tmp_path, monkeypatch):
    pin = test_formal_handoff._prepare(tmp_path, monkeypatch)
    packets = paired.read(tmp_path / "packets.json")
    sheet, rows = _data(packets, pin)
    test_formal_handoff._write(tmp_path / "sheet.json", sheet)
    # The result file was interrupted after the first response pair.
    (tmp_path / "result.jsonl").write_bytes(_lines(rows[:1]))
    return pin, packets


def test_cli_blind_dispute_and_retained_denominator(sample, tmp_path, monkeypatch):
    pin, packets = sample
    target = tmp_path / "review"

    def cli(*flags):
        args = [
            "model_review",
            tmp_path,
            pin,
            tmp_path,
            tmp_path / "sheet.json",
            tmp_path / "result.jsonl",
            target,
            "--approval",
            tmp_path / "approval.json",
            *flags,
        ]
        monkeypatch.setattr(sys, "argv", list(map(str, args)))
        model_review.main()

    cli()
    blind = paired.read(target / "blind.json")
    template = paired.read(target / "blank.json")
    assert len(blind) == 1 and len(template["votes"]) == 2
    for token in (
        *MODELS,
        "debug",
        "private-history",
        "attempt_id",
        "local-only",
        "expected_facts",
    ):
        assert token not in str((template, blind))
    monkeypatch.setattr(formal, "_labels", lambda *_: _labels(packets))
    votes = {code: _vote() for code in template["votes"]}
    code = next(iter(votes))
    left = {**template, "reviewer": "first", "votes": votes}
    right = {**left, "reviewer": "second", "votes": {**votes, code: _vote(False)}}
    judge = {**left, "reviewer": "third"}
    a, b, c = [tmp_path / f"{k}.json" for k in "abc"]
    for path, data in zip((a, b, c), (left, right, judge), strict=True):
        test_formal_handoff._write(path, data)

    def report(name, *extra):
        out = tmp_path / name
        cli("--reviews", a, b, "--output", out, *extra)
        return paired.read(out)

    assert report("open.json")["paired_answers"]["missing"] == 48
    result = report("closed.json", "--rulings", c)
    assert result["available"] == 1 and result["total"] == 48
    assert result["paired_answers"]["ties"] == 1
    assert (
        result["paired_answers"]["missing"] == 47
        and result["formal_status"] == "unverified"
    )
    for arm in result["by_arm"].values():
        assert arm["answer_accuracy"]["denominator"] == 48
        assert arm["answer_accuracy"]["value"] is None
        assert arm["citation_support"]["denominator"] == 48
    with pytest.raises(SystemExit):
        report("duplicate.json", "--rulings", a)
    wrong = deepcopy(left)
    wrong["votes"][code]["facts"][0]["reference"] = "E2"
    test_formal_handoff._write(a, wrong)
    with pytest.raises(SystemExit):
        report("invented.json")
    test_formal_handoff._write(a, left)
    with (tmp_path / "result.jsonl").open("ab") as stream:
        stream.write(b"\n")
    with pytest.raises(SystemExit):
        report("tampered.json")


def test_invalid_pair_and_unlicensed_stay_unscored(sample, tmp_path):
    pin, packets = sample
    docs = [{**packets[0], "case_id": f"x{i}"} for i in range(8)]
    sheet, rows = _data(docs, pin)
    sheet["cases"]["x0"]["models"][MODELS[1]] = False
    for row in rows:
        row["sheet_digest"] = digest(sheet)
    rows[1]["attempts"].pop(0)
    rows[2]["started_at"] = "2025-03-01T00:00:00Z"
    for attempt in rows[3]["attempts"]:
        attempt["status"] = "invalid_output"
    rows[4]["attempts"][1]["citation_ids"] = ["E2"]
    rows[5]["attempts"][0]["generated_text"] = "DeepSeek"
    rows[6].update(status="not_approved", paired=False, attempts=[])
    pool, coverage = model_review._results(_lines(rows[:-1]), docs, sheet)
    assert not pool
    assert [entry["reason"] for entry in coverage.values()] == [
        "no_permission",
        "incomplete",
        "no_permission",
        "invalid_response",
        "invalid_response",
        "identity_disclosed",
        "incomplete",
        "missing",
    ]
    assert coverage["x3"]["attempt_status"] == dict.fromkeys(MODELS, "invalid_output")
    run = {"manifest_sha256": pin, "coverage": coverage}
    target = tmp_path / "empty"
    model_review.prepare(target, pool, run)
    template = paired.read(target / "blank.json")
    assert not template["votes"]
    result = model_review.score(
        target,
        pool,
        run,
        _labels(docs),
        [{**template, "reviewer": n} for n in ("a", "b")],
    )
    assert result["paired_answers"]["missing"] == 8
    assert all(a["unresolved"] == 8 for a in result["by_arm"].values())


def test_mixed_runs_and_receipts_rejected(sample):
    pin, packets = sample
    docs = [{**packets[0], "case_id": f"x{i}"} for i in range(4)]
    sheet, rows = _data(docs, pin)
    for key, value in (
        ("digest", "changed"),
        ("sheet_digest", "changed"),
        ("case_id", "unknown"),
        ("scoring_turn", 1),
        ("attempts", rows[0]["attempts"][::-1]),
    ):
        with pytest.raises(ValueError):
            model_review._results(_lines([{**rows[0], key: value}]), docs, sheet)
    with pytest.raises(ValueError):
        model_review._results(_lines([*rows, rows[0]]), docs, sheet)
    rows[1]["attempts"][0]["attempt_id"] = rows[0]["attempts"][0]["attempt_id"]
    with pytest.raises(ValueError):
        model_review._results(_lines(rows), docs, sheet)


def test_balanced_pairs_and_score_only_observed_answers(sample, tmp_path):
    pin, packets = sample
    docs = [{**packets[0], "case_id": f"item{i}"} for i in range(4)]
    sheet, rows = _data(docs, pin)
    pool, coverage = model_review._results(_lines(rows), docs, sheet)
    run = {"manifest_sha256": pin, "coverage": coverage}
    target = tmp_path / "balanced"
    model_review.prepare(target, pool, run)
    blind = paired.read(target / "blind.json")
    mapping = paired.read(target / "key.json")
    assert len(blind) == 4 and len(mapping) == 8
    assert sum(mapping[r["choices"][0]["code"]]["arm"] == MODELS[1] for r in blind) == 2
    template = paired.read(target / "blank.json")
    votes = {code: _vote(m["arm"] == MODELS[1]) for code, m in mapping.items()}
    ballots = [{**template, "votes": votes, "reviewer": n} for n in ("first", "second")]
    result = model_review.score(target, pool, run, _labels(docs), ballots)
    assert result["paired_answers"]["wins"] == {MODELS[0]: 0, MODELS[1]: 4}
    assert result["paired_answers"]["missing"] == 0
    assert result["by_arm"][MODELS[0]]["answer_accuracy"]["value"] == 0
    assert result["by_arm"][MODELS[1]]["answer_accuracy"]["value"] == 1
    blind[0]["choices"][0]["text"] = "替换"
    test_formal_handoff._write(target / "blind.json", blind)
    with pytest.raises(ValueError):
        model_review.score(target, pool, run, _labels(docs), ballots)
