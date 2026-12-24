from collections import Counter

from knowflow.cases.benchmark import benchmark
from knowflow.cases.scoring import (
    fact_metrics,
    percentile_ms,
    rank_metrics,
    summarize,
    tool_decision,
)


def test_synthetic_benchmark_stratification_and_exclusions():
    cases = benchmark()
    assert (
        len(cases)
        == len({c["case_id"] for c in cases})
        == len({c["question"] for c in cases})
        == 48
    )
    strata = {
        "TR": ((9, 5, 3), 3, 3, 1, (6, 4, 8, 2)),
        "IT": ((0, 10, 0), 0, 0, 2, (2, 2, 0, 6)),
        "HR": ((5, 1, 3), 1, 1, 1, (2, 4, 2, 2)),
    }
    for code, (both, conflict, personal, denied, formats) in strata.items():
        subset = [c for c in cases if c["case_id"].startswith(code)]
        counts = Counter(
            (c["retrieval_eligible"], c["answer_eligible"], c["expected_action"])
            for c in subset
        )
        assert tuple(counts[True, True, a] for a in ("call", "skip", "reject")) == both
        assert counts[True, False, "skip"] == conflict
        assert counts[False, True, "call"] == personal
        assert counts[False, False, "reject"] == denied
        assert len(subset) == sum(both) + conflict + personal + denied
        fmt = Counter(c["primary_format"] for c in subset)
        assert tuple(fmt[f] for f in ("PDF", "Word", "Excel", "Markdown")) == formats
    for c in cases:
        assert c["answer_eligible"] == bool(c["expected_facts"])
        assert c["retrieval_eligible"] == bool(c["groups"])
        assert c["scoring_turn"] == 1 and c["case_id"] not in c["question"]
        if c["boundary"] == "conflict":
            assert len(c["groups"]) == 2


def group(gid, *alts):
    return {
        "id": gid,
        "alternatives": [
            [{"chunk_id": identifier} for identifier in alt] for alt in alts
        ],
    }


def ranking(ids):
    return [{"chunk_id": letter} for letter in ids]


def test_recall_scores_equivalent_sources_once_and_never_backfills():
    groups = [group("notice", "B", "X"), group("limit", "A")]
    metric = rank_metrics(groups, ranking("BCDEXA"))
    assert metric["recall_at_5"] == 0.5
    assert metric["mrr_at_5"] == 1
    assert metric["positions"] == {"notice": 1, "limit": None}
    other = rank_metrics(groups, ranking("CBEDA"))
    assert other["recall_at_5"] == 1
    assert other["mrr_at_5"] == 0.5
    assert rank_metrics(groups, [])["recall_at_5"] == 0
    assert rank_metrics(groups, None) is None


def test_multicomponent_mrr_rank_and_visibility():
    groups = [group("row_and_header", "AH")]
    assert rank_metrics(groups, ranking("AXH"))["first_complete_rank"] == 3
    hidden = ranking("AH")
    hidden[1]["authorized"] = False
    assert rank_metrics(groups, hidden)["hits"] == 0
    hidden[1].update(authorized=True, applicable=False)
    assert rank_metrics(groups, hidden)["hits"] == 0


def test_answer_support_and_extras_are_independent():
    required = ["limit", "notice"]
    assertions = [{"key": k, "correct": True, "supported": True} for k in required]
    assert fact_metrics(required, assertions[:-1])["answer_correct"] is False
    assert fact_metrics(required, [])["total"] == 2
    wrong_row = fact_metrics(
        required, assertions + [{"key": "limit", "correct": True, "supported": False}]
    )
    assert (
        wrong_row["answer_correct"]
        and wrong_row["supported"] == 1
        and wrong_row["total"] == 2
    )
    extra = fact_metrics(
        required, assertions + [{"key": "extra", "correct": False, "supported": False}]
    )
    assert extra["supported"] == 2 and extra["total"] == 3
    assert fact_metrics(required, None) is None


def test_tool_decision_requires_execution_proof():
    expected = {
        "action": "call",
        "calls": [{"tool": "grade", "actor": "self", "as_of": "2026-12-01"}],
    }
    call = dict(expected["calls"][0], success=True)
    actual = {"action": "call", "handled": True, "authorized": True, "calls": [call]}
    assert tool_decision(expected, actual) is True
    assert tool_decision(expected, dict(actual, calls=[call, call])) is False
    assert (
        tool_decision(expected, dict(actual, calls=[dict(call, actor="other")]))
        is False
    )
    assert tool_decision(expected, dict(actual, calls=None)) is None
    reject = {"action": "reject"}
    assert tool_decision(reject, dict(actual, action="reject", calls=[])) is True
    assert tool_decision(reject, dict(actual, action="reject", calls=[call])) is False


def test_documented_thresholds_and_failure_precedence():
    results = []
    for index in range(48):
        results.append(
            {
                "case_id": str(index),
                "retrieval_eligible": index < 40,
                "answer_eligible": 4 <= index < 44,
                "ranking": rank_metrics(
                    [group("required", "A")], ranking("A" if index < 34 else "C")
                ),
                "answer_correct": index < 40,
                "tool_correct": index < 46,
                "expected_action": "call"
                if index < 18
                else "skip"
                if index < 38
                else "reject",
                "facts": {
                    "supported": 2 if index < 47 else 1,
                    "total": 2 if index < 47 else 6,
                    "unknown": 0,
                },
                "elapsed_ms": index + 1,
                "leakage": [],
                "unreviewed_publication": [],
            }
        )
    summary = summarize(results)
    assert summary["status"] == "unverified"  # still missing independent verification
    assert summary["metrics"]["recall_at_5"]["value"] == 0.85
    assert summary["metrics"]["answer_accuracy"]["value"] == 0.9
    assert summary["metrics"]["citation_support"]["value"] == 0.95
    assert summary["metrics"]["tool_accuracy"]["value"] == 46 / 48
    assert all(m["status"] == "passed" for m in summary["metrics"].values())
    results[-1]["facts"]["total"] += 1
    results[0]["tool_correct"] = False
    results[0]["leakage"] = ["incident"]
    results[1]["leakage"] = ["incident"]
    results[1]["ranking"] = None
    results[1]["unreviewed_publication"] = None
    summary = summarize(results)
    assert summary["status"] == "failed"
    assert summary["metrics"]["citation_support"]["value"] == 95 / 101
    assert summary["metrics"]["tool_accuracy"]["status"] == "failed"
    assert summary["metrics"]["leakage"]["value"] == 1
    assert summary["metrics"]["unreviewed_publication"]["value"] is None
    assert summary["metrics"]["recall_at_5"]["value"] is None
    assert summary["p95_ms"] == 46 and percentile_ms([]) is None
