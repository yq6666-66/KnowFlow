"""Frozen, document-only diagnostics. Nothing here publishes a chat response."""

from __future__ import annotations

from collections import Counter
from functools import lru_cache
from math import isfinite

from fastapi import HTTPException

from ..db import digest
from ..parsing import parse_document
from ..retrieval import fetch_chunk
from .benchmark import REVISION, benchmark
from .corpus import supplemental_documents
from .scoring import normalize, percentile_ms, rank_metrics

MODELS = {"primary_model": "deepseek-flash", "secondary_model": "deepseek-v4-pro"}
_DOCS = {
    c["case_id"]: c["question"]
    for c in benchmark()
    if c["retrieval_eligible"] and c["expected_action"] != "call"
}
_ORDER = tuple(dict.fromkeys(("TR10", "IT01", "HR06", *_DOCS)))
MAX_CASES = len(_ORDER)


def approved_question(question: str) -> bool:
    return question in _DOCS.values()


@lru_cache(maxsize=1)
def _corpus() -> frozenset[str]:
    # Never derive the allowlist from mutable knowledge-base rows or target labels.
    return frozenset(
        item.text
        for doc in supplemental_documents()
        for item in parse_document(doc["filename"], doc["data"])
        if not item.requires_review
    )


def approved_evidence(text: str) -> bool:
    return text in _corpus()


def gateway_status():
    from ..deepseek import status

    return status()


def prompt_version():
    from ..deepseek import PROMPT_VERSION

    return PROMPT_VERSION


def invoke(**kwargs):
    from ..deepseek import generate

    return generate(**kwargs)


def plan(revision, cases, limit, confirmed):
    if revision != REVISION or cases != benchmark():
        raise HTTPException(409, "双模型实验仅允许未修改的内置合成题集。")
    enabled = confirmed and gateway_status()["enabled"]
    return {
        "models": MODELS,
        "case_ids": list(_ORDER[:limit]),
        "consent": confirmed,
        "enabled": enabled,
        "prompt_version": prompt_version() if enabled else None,
        "retrieval": "hybrid_top5",
        "scoring": "literal-facts-and-source-groups-v1",
    }


def prepare(conn, config, sample, observation):
    """Freeze the actual top five, without using the answer key to filter or reorder."""
    if observation.get("ranking") is None or not observation["hits"]:
        return None
    if _DOCS.get(sample["case_id"]) != sample["question"]:
        return None
    evidence = []
    for rank, hit in enumerate(observation["hits"][:5], 1):
        row = fetch_chunk(conn, config["actor"], hit["chunk_id"])
        if (
            not row
            or row["kb_id"] != "eval"
            or row["build_id"] != hit["build_id"]
            or row["version_id"] != hit["version_id"]
            or row["requires_review"]
            or not approved_evidence(row["text"])
        ):
            return None
        hit["evidence_id"] = f"E{rank}"
        hit["locator"] = row["locator"]
        hit["text_digest"] = digest(row["text"])
        evidence.append(
            {
                "id": hit["evidence_id"],
                "chunk_id": hit["chunk_id"],
                "text": row["text"],
            }
        )
    if sum(len(r["text"].encode()) for r in evidence) > 2800:
        return None
    return evidence


def _amount(value):
    return (
        value
        if type(value) in (int, float) and isfinite(value) and value >= 0
        else None
    )


def _count(value):
    return value if type(value) is int and value >= 0 else None


def observe(row, config, sample, evidence, base):
    requested = MODELS[row["variant"]]
    raw = invoke(
        actor=config["actor"],
        model=requested,
        purpose="evaluation",
        request_id=f"{row['run_id']}:{sample['case_id']}",
        question=sample["question"],
        evidence=[dict(item) for item in evidence],
        scope_revision=config["scope_revision"],
    )
    # Persist only approved fields. An unexpected model cannot take a planned slot.
    status = raw.get("status", "invalid_response")
    actual = raw.get("model")
    text, refs = raw.get("generated_text"), raw.get("citation_ids")
    if status == "ok" and actual != requested:
        status = "model_mismatch"
    if status == "ok" and not (
        isinstance(text, str)
        and text.strip()
        and isinstance(refs, list)
        and all(isinstance(ref, str) for ref in refs)
    ):
        status = "invalid_response"
    generation = {
        "status": status,
        "model": actual,
        "attempt_id": raw.get("attempt_id"),
        "generated_text": text if status == "ok" else None,
        "citation_ids": refs if status == "ok" else [],
        "cost_cny": _amount(raw.get("cost_cny")),
        "prompt_tokens": _count(raw.get("prompt_tokens")),
        "completion_tokens": _count(raw.get("completion_tokens")),
        "duration_ms": _amount(raw.get("duration_ms")),
    }
    result = {
        **base,
        "selected": True,
        "retrieval_ms": base.get("elapsed_ms"),
        "elapsed_ms": generation["duration_ms"],
        "generation": generation,
        "evidence_digest": digest([sample["question"], evidence]),
        "fact_match": None,
        "citation_match": None,
        "status": "unverified",
        "reason": "生成未成功或返回模型不符，不能作为成功样本。",
    }
    if status != "ok":
        return result
    facts = {
        fact: normalize(fact) in normalize(text) for fact in sample["expected_facts"]
    }
    sources = {h["evidence_id"]: h for h in base["hits"]}
    cited = [sources[key] for key in dict.fromkeys(refs) if key in sources]
    ranking = rank_metrics(base["source_groups"], cited)
    coverage = ranking["complete"] and all(ref in sources for ref in refs)
    match = all(facts.values()) if facts else None
    result.update(
        fact_checks=facts,
        fact_match=match,
        citation_match=coverage,
        citation_groups=ranking["positions"],
    )
    if not coverage or match is False:
        result.update(
            status="failed", reason="关键事实短语或引用证据组不完整，请核对原文。"
        )
    elif sample["boundary"]:
        result["reason"] = "涉及冲突或越权子请求，需人工复核处理边界。"
    else:
        result.update(
            status="passed", reason="关键短语和引用组均命中，语义与新增断言待人工复核。"
        )
    return result


def _total(values):
    return sum(values) if values and None not in values else None


def summary(observations, config, variant):
    selected = [r for r in observations if r.get("selected")]
    calls = [r["generation"] for r in selected if r.get("generation")]
    success = [r for r in selected if r.get("generation", {}).get("status") == "ok"]
    planned = len(config["model_plan"]["case_ids"])
    attempts = [r for r in calls if r["attempt_id"] or r["status"] == "ok"]
    times = [r["duration_ms"] for r in attempts if r["duration_ms"] is not None]
    cost = _total([r["cost_cny"] for r in calls])
    tokens = _total(
        [r[k] for r in calls for k in ("prompt_tokens", "completion_tokens")]
    )
    answers = [r for r in success if r.get("fact_match") is not None]
    failed = sum(r["status"] != "ok" for r in attempts)
    return {
        "model": MODELS[variant],
        "planned": planned,
        "generated": len(success),
        "answer_observed": len(answers),
        "fact_matches": sum(r["fact_match"] for r in answers),
        "citation_matches": sum(r["citation_match"] for r in success),
        "missing": planned - len(success),
        "statuses": dict(Counter(r["status"] for r in calls)),
        "attempts": len(attempts),
        "failed_attempts": failed,
        "failure_rate": failed / len(attempts) if attempts else None,
        "latency_scope": "generation_only",
        "timed": len(times),
        "p50_ms": percentile_ms(times, 50),
        "p95_ms": percentile_ms(times),
        "token_usage": tokens,
        "cost": cost,
        "cost_per_call": cost / len(calls) if cost is not None else None,
    }


def paired(left, right, plan):
    before, after = [{r["case_id"]: r for r in rows} for rows in (left, right)]
    changes = Counter()
    unmatched = []
    for key in plan["case_ids"]:
        a, b = before.get(key), after.get(key)
        if not (
            a
            and b
            and a.get("evidence_digest")
            and a["evidence_digest"] == b.get("evidence_digest")
        ):
            unmatched.append({"case_id": key, "reason": "证据快照缺失或不同"})
            continue
        if any(
            r.get("generation", {}).get("status") != "ok"
            or r["generation"]["model"] != model
            for r, model in (
                (a, MODELS["primary_model"]),
                (b, MODELS["secondary_model"]),
            )
        ):
            unmatched.append({"case_id": key, "reason": "生成缺证或模型不符"})
            continue
        changes["matched"] += 1
        if a["fact_match"] is None or b["fact_match"] is None:
            continue
        delta = int(b["fact_match"]) - int(a["fact_match"])
        changes[
            "improved" if delta > 0 else "regressed" if delta < 0 else "unchanged"
        ] += 1
        changes["answer_pairs"] += 1
    count = changes["answer_pairs"]
    return {
        **{
            k: changes[k]
            for k in ("matched", "improved", "regressed", "unchanged", "answer_pairs")
        },
        "expected": len(plan["case_ids"]),
        "unmatched": unmatched,
        "delta": (changes["improved"] - changes["regressed"]) / count
        if count and not unmatched
        else None,
        "reason": "存在不可比样本，不报告完整差值。" if unmatched else None,
    }
