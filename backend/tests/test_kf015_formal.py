"""Synthetic offline ballots. No private tasks, execution logs or model calls."""

import sys
from copy import deepcopy

import pytest

from knowflow.cases import formal, formal_review, formal_run
from knowflow.db import digest


def _sample():
    tools = [
        {"id": "T1", "text": "模拟报名人数为 7 人"},
        {"id": "T2", "text": "模拟剩余名额为 3 人"},
    ]
    hits = [
        {"filename": "展览.md", "locator": str(i), "chunk_id": str(i), "text": text}
        for i, text in enumerate(("甲馆签到", "乙馆领卡", "丙馆寄存"), 1)
    ]
    candidates = {}
    for arm, ids in (
        ("one_agent", ["E1", "T1"]),
        ("three_agents", ["E1", "E2", "T1", "T2"]),
    ):
        answer = "甲馆签到，报名 7 人。"
        if "T2" in ids:
            answer += "乙馆领卡，剩余 3 个名额。"
        candidates[arm] = {
            "agent": {
                "candidate": answer,
                "draft": answer,
                "action": "call",
                "proposed_calls": [],
                "ref": ids[0],
                "refs": ids,
                "tool_references": deepcopy(tools),
            }
        }
    tasks = [{"case_id": key, "question": "展览安排？"} for key in ("demo1", "demo2")]
    observations = [
        {
            "case_id": task["case_id"],
            "retrieval": {m: {"hits": hits} for m in formal_run.MODES},
            "candidates": deepcopy(candidates),
        }
        for task in tasks
    ]
    labels = [
        {
            "case_id": task["case_id"],
            "retrieval_eligible": True,
            "answer_eligible": True,
            "expected_facts": ["甲馆签到"],
            "expected_action": "call",
            "expected_calls": [],
        }
        for task in tasks
    ]
    return tasks, observations, labels


def _sheets(blind, key):
    summary = {
        "manifest_sha256": "demo",
        "blind_digest": digest(blind),
        "key_digest": digest(key),
    }
    reviews = []
    for name in ("a", "b", "c"):
        votes = {}
        for row in blind:
            for choice in row["choices"]:
                ids = choice.get("citation_ids", [choice["citation"]])
                reference = ", ".join(reversed(ids)) if name == "a" else ",".join(ids)
                fact = {
                    "key": "F1",
                    "correct": True,
                    "supported": True,
                    "reference": reference,
                }
                votes[choice["code"]] = {"facts": [fact], "boundary_respected": True}
        reviews.append({**summary, "reviewer": name, "votes": votes})
    return summary, reviews


def test_each_arm_displays_and_scores_all_its_own_evidence():
    tasks, observations, labels = _sample()
    blind, key = formal_run._blind(tasks, observations)
    assert all(arm not in str(blind) for arm in formal_run.ARMS)
    for row in blind:
        assert [r["id"] for r in row["references"]] == ["E1", "E2", "E3"]
        assert [r["id"] for r in row["tool_references"]] == ["T1", "T2"]
        for choice in row["choices"]:
            arm = key[choice["code"]]["arm"]
            assert choice["citation"] == "E1"
            assert (
                choice["citation_ids"]
                == observations[0]["candidates"][arm]["agent"]["refs"]
            )
    groups = [{"id": "pair", "alternatives": [[{"chunk_id": "1"}, {"chunk_id": "2"}]]}]
    formal_run._diagnostic(observations[0], labels[0], groups)
    arms = observations[0]["candidates"]
    assert not arms["one_agent"]["citation_match"]
    assert arms["three_agents"]["citation_match"]
    summary, sheets = _sheets(blind, key)
    result = formal_review.aggregate(labels, key, summary, sheets[:2], blind=blind)
    for arm in result["by_arm"].values():
        assert arm["citation_support"]["value"] == 1
        assert arm["citation_support"]["denominator"] == 2
    assert formal_review.tool_score(labels[0], arms["one_agent"]["agent"]) is None


def test_missing_or_misbound_evidence_cannot_support_an_assertion():
    tasks, observations, labels = _sample()
    blind, key = formal_run._blind(tasks, observations)
    summary, sheets = _sheets(blind, key)
    with pytest.raises(ValueError):
        formal_review.aggregate(labels, key, summary, sheets[:2])
    wrong = deepcopy(key)
    code = blind[0]["choices"][0]["code"]
    wrong[code]["case_id"] = tasks[1]["case_id"]
    with pytest.raises(ValueError):
        formal_review._checked_choices(blind, wrong, observations)
    choice = blind[0]["choices"][0]
    choice["citation_ids"].append("E3")
    with pytest.raises(ValueError):
        formal_review._checked_choices(blind, key, observations)


def test_uncited_answer_may_be_judged_unsupported_without_borrowing_evidence():
    tasks, observations, labels = _sample()
    observations[0]["candidates"]["one_agent"]["agent"].update(ref=None, refs=[])
    blind, key = formal_run._blind(tasks, observations)
    summary, sheets = _sheets(blind, key)
    code = next(k for k, v in key.items() if v["arm"] == "one_agent")
    for ballot in sheets[:2]:
        ballot["votes"][code]["facts"][0]["supported"] = False
    report = formal_review.aggregate(labels, key, summary, sheets[:2], blind=blind)
    assert report["by_arm"]["one_agent"]["citation_support"]["value"] == 0.5
    sheets[1]["votes"][code]["facts"][0]["reference"] = "E1"
    with pytest.raises(ValueError):
        formal_review.aggregate(labels, key, summary, sheets[:2], blind=blind)


@pytest.mark.parametrize(
    ("reviewer", "reference"),
    [
        (0, "E2"),
        (1, "T2"),
        (2, "E1,T2"),
        (0, "E3"),
        (1, "T9"),
        (0, "E1,E1"),
        (1, "E1,"),
        (0, ""),
    ],
)
def test_votes_and_rulings_cannot_borrow_or_invent_sources(reviewer, reference):
    tasks, observations, labels = _sample()
    blind, key = formal_run._blind(tasks, observations)
    summary, sheets = _sheets(blind, key)
    code = next(k for k, v in key.items() if v["arm"] == "one_agent")
    sheets[reviewer]["votes"][code]["facts"][0]["reference"] = reference
    with pytest.raises(ValueError):
        formal_review.aggregate(
            labels, key, summary, sheets[:2], sheets[2], blind=blind
        )


@pytest.mark.parametrize("invalid", ["tool", "missing", "duplicate", "primary", "id"])
def test_invalid_candidates_never_enter_blinding(invalid):
    tasks, observations, _ = _sample()
    agents = observations[0]["candidates"]
    candidate = agents["three_agents"]["agent"]
    if invalid == "tool":
        candidate["tool_references"][0]["text"] = "不一致"
    elif invalid == "missing":
        candidate["tool_references"].pop()
    elif invalid == "duplicate":
        for arm in agents.values():
            arm["agent"]["tool_references"][1]["id"] = "T1"
    elif invalid == "primary":
        candidate["ref"] = "T1"
    else:
        candidate["refs"].append("E9")
    with pytest.raises(ValueError):
        formal_run._blind(tasks, observations)


@pytest.mark.parametrize("legacy", [True, False])
def test_cli_audits_frozen_observations_before_scoring(tmp_path, monkeypatch, legacy):
    tasks, observations, labels = _sample()
    if legacy:
        for row in observations:
            for arm in row["candidates"].values():
                arm["agent"].pop("refs")
                arm["agent"].pop("tool_references")
    blind, key = formal_run._blind(tasks, observations)
    if legacy:
        for row in blind:
            row.pop("tool_references")
            for choice in row["choices"]:
                choice.pop("citation_ids")
    summary, sheets = _sheets(blind, key)
    summary["observations_digest"] = digest(observations)
    monkeypatch.setattr(formal, "validate", lambda *_: None)
    monkeypatch.setattr(formal, "_labels", lambda *_: labels)
    for name, data in (
        ("key", key),
        ("observations", observations),
        ("blind", blind),
        ("summary", summary),
        ("a", sheets[0]),
        ("b", sheets[1]),
    ):
        formal_run.write(tmp_path, name + ".json", data)
    args = [
        "review",
        tmp_path,
        "demo",
        tmp_path,
        tmp_path / "out.json",
        "--reviews",
        tmp_path / "a.json",
        tmp_path / "b.json",
    ]
    monkeypatch.setattr(sys, "argv", list(map(str, args)))
    formal_review.main()
    result = formal_review._load(tmp_path / "out.json")
    assert result["by_arm"]["one_agent"]["citation_support"]["value"] == 1
    # A different answer with plausible IDs still fails the observation binding.
    blind[0]["choices"][0]["text"] = "替换答案"
    with pytest.raises(ValueError):
        formal_review._checked_choices(blind, key, observations)
