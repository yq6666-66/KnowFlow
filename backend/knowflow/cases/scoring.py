"""Deterministic, side-effect free scoring for frozen evaluation records.

An observation is independent of its label. A missing observation is None.
The scorer never sends a reference answer or a label to retrieval/generation.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from fractions import Fraction
from typing import Any

Json = dict[str, Any]


def normalize(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).casefold())


def _matches(hit: Json, ref: Json) -> bool:
    """Compare an authorized candidate to a versioned source or a synthetic fixture."""
    if (
        hit.get("authorized") is False
        or hit.get("applicable") is False
        or hit.get("requires_review")
    ):
        return False
    for key in ("chunk_id", "version_id", "document_id", "locator"):
        if ref.get(key) and str(hit.get(key)) != str(ref[key]):
            return False
    body = normalize(hit.get("text") or "")
    terms = ref.get("terms", [])
    if any(normalize(term) not in body for term in terms):
        return False
    return bool(
        terms or ref.get("chunk_id") or ref.get("document_id") or ref.get("version_id")
    )


def rank_metrics(groups: list[Json], hits: list[Json] | None) -> Json | None:
    """First pass only. Each group is OR-of-ANDs. Never pull item six into a vacancy."""
    if hits is None or not groups:
        return None
    positions: dict[str, int | None] = {}
    for group in groups:
        best = None
        for alternative in group["alternatives"]:
            required = [
                next(
                    (i for i, hit in enumerate(hits[:5], 1) if _matches(hit, ref)), None
                )
                for ref in alternative
            ]
            if required and None not in required:
                last = max(required)
                best = min(best, last) if best is not None else last
        positions[group["id"]] = best
    found = [position for position in positions.values() if position is not None]
    return {
        "positions": positions,
        "hits": len(found),
        "total": len(groups),
        "recall_at_5": len(found) / len(groups),
        "first_complete_rank": min(found) if found else None,
        "mrr_at_5": 1 / min(found) if found else 0,
        "complete": len(found) == len(groups),
    }


def fact_metrics(required: list[str], assertions: list[Json] | None) -> Json | None:
    """Asserted truth and source support are independently reviewed, keyed by fact identity."""
    if assertions is None:
        return None
    facts = {key: [] for key in required}
    for assertion in assertions:
        facts.setdefault(assertion["key"], []).append(assertion)
    support, truth = {}, {}
    for key, items in facts.items():
        # A required omission is known wrong. A missing assessment is unknown.
        support[key] = _all([item.get("supported") for item in items])
        truth[key] = _all([item.get("correct") for item in items])
    return {
        "answer_correct": _all([truth[key] for key in required]) if required else None,
        "support": support,
        "supported": sum(x is True for x in support.values()),
        "total": len(support),
        "unknown": sum(x is None for x in support.values()),
    }


def _all(values: list[bool | None]) -> bool | None:
    if not values or False in values:
        return False
    return None if None in values else True


def tool_decision(expected: Json, actual: Json | None) -> bool | None:
    """A gateway intent alone cannot prove the number of executions at the tool."""
    if actual is None:
        return None
    checks = [
        actual["action"] == expected["action"] if actual.get("action") else None,
        actual.get("handled"),
        actual.get("authorized"),
    ]
    target = expected.get("calls", [])
    calls = actual.get("calls")
    if calls is None:
        checks.append(None)
    else:
        checks.append(len(calls) == len(target))
        for want, got in zip(target, calls):
            for k, v in want.items():
                checks.append(got[k] == v if k in got else None)
            checks.append(got.get("success"))
    return _all(checks)


def percentile_ms(values: list[float], pct: int = 95) -> float | None:
    if not values:
        return None
    return sorted(values)[(len(values) * pct + 99) // 100 - 1]


def _metric(numerator, denominator, unknown, minimum):
    value = Fraction(numerator, denominator) if denominator and not unknown else None
    return {
        "numerator": float(numerator),
        "denominator": denominator,
        "missing": unknown,
        "value": float(value) if value is not None else None,
        "target": float(minimum),
        "status": "unverified"
        if value is None
        else "passed"
        if value >= minimum
        else "failed",
    }


def summarize(results: list[Json]) -> Json:
    """One record per preselected case, including skipped or interrupted observations."""
    ids = [r["case_id"] for r in results]
    if len(ids) != len(set(ids)):
        raise ValueError("同一运行不得重复计入同一案例")
    doc = [r for r in results if r["retrieval_eligible"]]
    answer = [r for r in results if r["answer_eligible"]]
    known = [r["ranking"] for r in doc if r.get("ranking") is not None]
    score = sum((Fraction(x["hits"], x["total"]) for x in known), Fraction(0))
    facts = [r["facts"] for r in results if r.get("facts") is not None]
    metrics = {
        "recall_at_5": _metric(
            score, len(doc), len(doc) - len(known), Fraction(85, 100)
        ),
        "answer_accuracy": _metric(
            sum(r.get("answer_correct") is True for r in answer),
            len(answer),
            sum(r.get("answer_correct") is None for r in answer),
            Fraction(9, 10),
        ),
        "citation_support": _metric(
            sum(x["supported"] for x in facts),
            sum(x["total"] for x in facts),
            len(results) - len(facts) + sum(bool(x["unknown"]) for x in facts),
            Fraction(95, 100),
        ),
        "tool_accuracy": _metric(
            sum(r.get("tool_correct") is True for r in results),
            len(results),
            sum(r.get("tool_correct") is None for r in results),
            Fraction(95, 100),
        ),
    }
    for key in ("leakage", "unreviewed_publication"):
        missing = sum(r.get(key) is None for r in results)
        events = {x for r in results for x in (r.get(key) or [])}
        metrics[key] = {
            "value": len(events) if events or results and not missing else None,
            "target": 0,
            "missing": missing,
            "observed": len(results) - missing,
            "status": "failed"
            if events
            else "unverified"
            if missing or not results
            else "passed",
        }
    states = {item["status"] for item in metrics.values()}
    # Even complete per-case safety observations cannot certify the release by themselves.
    measured = [r["elapsed_ms"] for r in results if r.get("elapsed_ms") is not None]
    return {
        "metrics": metrics,
        "count": len(results),
        "status": "failed" if "failed" in states else "unverified",
        "independent_review": "unverified",
        "mrr_at_5": sum(r["mrr_at_5"] for r in known) / len(doc)
        if doc and len(doc) == len(known)
        else None,
        "complete_groups": sum(r["complete"] for r in known),
        "complete_coverage": sum(r["complete"] for r in known) / len(doc)
        if doc and len(doc) == len(known)
        else None,
        "retrieval_measured": len(known),
        "tool_distribution": dict(Counter(r["expected_action"] for r in results)),
        "p50_ms": percentile_ms(measured, 50),
        "p95_ms": percentile_ms(measured),
        "timed": len(measured),
    }
