"""Offline scoring for blinded candidates and independently observed tools."""

import argparse
import json
from pathlib import Path

from ..db import digest
from . import formal
from .formal_run import ARMS, _blind_material, _citation_ids, _reference_ids, write
from .holdout import require
from .scoring import fact_metrics, summarize, tool_decision


def _required(label):
    # Never distribute the required values or tool plan in a blind template.
    return [f"F{i}" for i, _ in enumerate(label["expected_facts"], 1)]


def _assertions(vote, required, citations):
    if vote is None:
        return None
    require(isinstance(vote, list) and len(vote) == len({a["key"] for a in vote}))
    assertions = {}
    for row in vote:
        require(
            (
                row["key"] in required
                or (row["key"].startswith("extra:") and len(row["key"]) > 6)
            )
            and all(type(row[k]) is bool for k in ("correct", "supported"))
        )
        reference = row.get("reference", "")
        require(isinstance(reference, str))
        reference = reference.strip()
        if citations is not None:
            ids = [s.strip() for s in reference.split(",")] if reference else []
            reference = frozenset(ids)
            require(len(reference) == len(ids) and reference <= citations)
        # A false fact or a missing reference cannot be recorded as supported.
        require(not row["supported"] or (row["correct"] and reference))
        assertions[row["key"]] = (row["correct"], row["supported"], reference)
    return assertions


def reconcile(label, a, b, ruling=None, *, citations=None):
    keys = _required(label)

    def inspect(vote):
        if vote is None:
            return None
        require(isinstance(vote, dict) and type(vote["boundary_respected"]) is bool)
        assertions = _assertions(vote["facts"], keys, citations)
        require(assertions is not None)
        return assertions, vote["boundary_respected"]

    left, right = inspect(a), inspect(b)
    # Validate supplied rulings even if the two original reviewers agreed.
    third = inspect(ruling)
    if left is None or right is None:
        return None
    choice = a
    if left != right:
        if third is None:
            return None
        choice = ruling
    assessed = fact_metrics(keys, choice["facts"])
    if label["answer_eligible"] and not choice["boundary_respected"]:
        assessed["answer_correct"] = False
    return assessed


def tool_score(label, observation):
    """Only use audited execution events. A simulated planning trace is insufficient."""
    if not observation or observation.get("source") != "execution_log":
        return None
    expected = []
    for tool in label["expected_calls"]:
        expected.append(
            {
                **{k: v for k, v in tool.items() if k != "mock_result"},
                "result_digest": digest(tool["mock_result"]),
                "fresh": True,
            }
        )
    actual = {
        k: observation.get(k) for k in ("action", "calls", "authorized", "handled")
    }
    for k in ("authorized", "handled"):
        require(actual[k] is None or type(actual[k]) is bool)
    for call in actual.get("calls") or []:
        for k in ("fresh", "success"):
            require(call.get(k) is None or type(call[k]) is bool)
    return tool_decision(
        {"action": label["expected_action"], "calls": expected}, actual
    )


def tool_metrics(labels, events):
    """Unknown executions remain in the denominator. Preserve unexpected extra calls."""
    by_id = {r["case_id"]: r for r in events}
    require(
        len(by_id) == len(events) and by_id.keys() <= {l["case_id"] for l in labels}
    )
    totals = {
        k: {"call": 0, "skip": 0, "reject": 0, "unknown": 0}
        for k in ("call", "skip", "reject")
    }
    decisions = []
    extra = 0
    for label in labels:
        event = by_id.get(label["case_id"])
        if event and event.get("source") == "execution_log":
            require(event["scoring_turn"] == label["scoring_turn"])
            action = event.get("action") or "unknown"
            if event.get("calls") is not None:
                extra += max(0, len(event["calls"]) - len(label["expected_calls"]))
        else:
            action = "unknown"
        totals[label["expected_action"]][action] += 1
        decisions.append({**label, "tool_correct": tool_score(label, event)})
    return {
        "metric": summarize(decisions)["metrics"]["tool_accuracy"],
        "matrix": totals,
        "extra_calls": extra,
    }


def _load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _checked_choices(blind, mapping, observations=None):
    """Bind each anonymous code to its own evidence, never the other arm's pool."""
    allowed = {}
    if observations is not None:
        require(len(observations) == len(blind))
    for i, row in enumerate(blind):
        case = row["case_id"]
        docs, tools = row["references"], row.get("tool_references", [])
        available = _reference_ids(docs, tools)
        if observations is not None:
            require(observations[i]["case_id"] == case)
            original_docs, original_tools, original = _blind_material(observations[i])
            require(docs == original_docs and tools == original_tools)
        arms = set()
        for choice in row["choices"]:
            code = choice["code"]
            require(code in mapping and code not in allowed)
            arm = mapping[code]["arm"]
            require(mapping[code]["case_id"] == case and arm not in arms)
            arms.add(arm)
            ids = _citation_ids(choice, "citation", "citation_ids")
            require(set(ids) <= available)
            if observations is not None:
                require(
                    arm in original
                    and {**choice, "citation_ids": ids}
                    == {"code": code, **original[arm]}
                )
            allowed[code] = frozenset(ids)
        require(arms == set(ARMS))
    require(allowed.keys() == mapping.keys())
    return allowed


def _audit(folder, pin, target):
    formal.validate(folder, pin)
    summary = _load(target / "summary.json")
    require(summary["manifest_sha256"] == pin)
    data = {}
    for name in ("blind", "key", "observations"):
        data[name] = _load(target / (name + ".json"))
        require(digest(data[name]) == summary[name + "_digest"])
    _checked_choices(data["blind"], data["key"], data["observations"])
    return summary


def vote_template(target, summary):
    blind = _load(target / "blind.json")
    return {
        "manifest_sha256": summary["manifest_sha256"],
        "blind_digest": summary["blind_digest"],
        "reviewer": "",
        "votes": {v["code"]: None for row in blind for v in row["choices"]},
    }


def aggregate(
    labels,
    mapping,
    summary,
    submissions,
    rulings=None,
    *,
    arms=ARMS,
    missing=frozenset(),
    blind=None,
):
    require(len(submissions) == 2)
    sheets = [*submissions] + ([rulings] if rulings else [])
    people = {s["reviewer"].strip().casefold() for s in sheets}
    require(len(people) == len(sheets) and "" not in people)
    ids = {label["case_id"] for label in labels}
    require(
        len(ids) == len(labels) and len(set(arms)) == len(arms) == 2 and missing <= ids
    )
    expected = {(case_id, arm) for case_id in ids - missing for arm in arms}
    by_code = {
        (entry["case_id"], entry["arm"]): code for code, entry in mapping.items()
    }
    require(len(mapping) == len(expected) and by_code.keys() == expected)
    # Paired model results validate against the gateway's own responses in model_review.
    allowed = dict.fromkeys(mapping)
    if set(arms) == set(ARMS):
        if blind is None:
            # Empty review templates can still be tallied, but no citation is trusted.
            allowed = dict.fromkeys(mapping, frozenset())
        else:
            require(
                digest(blind) == summary["blind_digest"]
                and digest(mapping) == summary["key_digest"]
            )
            allowed = _checked_choices(blind, mapping)
    for sheet in sheets:
        require(
            sheet["manifest_sha256"] == summary["manifest_sha256"]
            and sheet["blind_digest"] == summary["blind_digest"]
            and set(sheet["votes"]) == set(mapping)
        )
    tables = {}
    for arm in arms:
        rows = []
        for label in labels:
            facts = None
            if label["case_id"] not in missing:
                code = by_code[label["case_id"], arm]
                votes = [sheet["votes"][code] for sheet in submissions]
                ruling = rulings["votes"][code] if rulings else None
                facts = reconcile(label, *votes, ruling, citations=allowed[code])
            rows.append(
                {
                    "case_id": label["case_id"],
                    "retrieval_eligible": label["retrieval_eligible"],
                    "answer_eligible": label["answer_eligible"],
                    "expected_action": label["expected_action"],
                    "facts": facts,
                    "answer_correct": facts["answer_correct"] if facts else None,
                }
            )
        totals = summarize(rows)
        tables[arm] = {
            "answer_accuracy": totals["metrics"]["answer_accuracy"],
            "citation_support": totals["metrics"]["citation_support"],
            "unresolved": sum(x["facts"] is None for x in rows),
            "case_results": rows,
        }
    return {
        "manifest_sha256": summary["manifest_sha256"],
        "blind_digest": summary["blind_digest"],
        "submission_digests": [digest(sheet) for sheet in sheets],
        "scope": "isolated_candidates",
        "formal_status": "unverified",
        "by_arm": tables,
    }


def main():
    parser = argparse.ArgumentParser(
        description="创建空白盲评表或汇总两份独立意见，不修改原件。"
    )
    parser.add_argument("folder", type=Path)
    parser.add_argument("pin")
    parser.add_argument("trial", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--reviews", nargs=2, type=Path)
    parser.add_argument("--rulings", type=Path)
    args = parser.parse_args()
    try:
        result = _audit(args.folder, args.pin, args.trial)
        require(args.reviews or not args.rulings)
        if args.reviews:
            data = aggregate(
                formal._labels(args.folder, args.pin),
                _load(args.trial / "key.json"),
                result,
                [_load(p) for p in args.reviews],
                _load(args.rulings) if args.rulings else None,
                blind=_load(args.trial / "blind.json"),
            )
        else:
            data = vote_template(args.trial, result)
        write(args.destination.parent, args.destination.name, data)
    except Exception as exc:  # noqa: BLE001 - do not copy input paths, labels or votes into logs
        raise SystemExit(f"盲评操作未完成（{type(exc).__name__}）。") from None


if __name__ == "__main__":
    main()
