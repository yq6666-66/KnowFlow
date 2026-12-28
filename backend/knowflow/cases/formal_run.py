"""Private local candidate collection. Never invoke a provider, publish, or execute a tool."""

import json
import re
import secrets
from datetime import date
from time import perf_counter
from unittest.mock import patch

from .. import agents, business
from ..db import digest
from ..retrieval import embedding_profile, reranker_profile, terms
from . import agent_eval, formal, isolated
from .holdout import require
from .scoring import normalize, percentile_ms, rank_metrics

MODES = ("keyword", "vector", "hybrid", "rerank")
ARMS = ("one_agent", "three_agents")


def write(folder, name, data):
    with (folder / name).open("x", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _snapshot(hit):
    return {
        k: hit[k]
        for k in ("filename", "locator", "text", "chunk_id", "requires_review")
    }


def _observe(conn, task, ledger):
    results, elapsed, pool_digest = isolated._search(conn, task)
    # The fixed scoring turn restates the changed conditions. No label-dependent expansion.
    observations = {
        name: {
            "hits": [_snapshot(h) for h in results[name]],
            "elapsed_ms": elapsed[name],
            "fallback": name == "rerank"
            and any(
                h["reranker"] in {"rrf-only", "rrf-fallback"} for h in results[name]
            ),
        }
        for name in MODES
    }
    shared = [
        {**r, "evidence_id": f"E{i}"}
        for i, r in enumerate(observations["rerank"]["hits"], 1)
    ]
    inputs_digest = digest([task, ledger, shared])
    candidates = {}
    for arm in ARMS:
        start = perf_counter()
        with (
            patch.object(
                agents, "today", return_value=date.fromisoformat(task["as_of"])
            ),
            patch.object(business, "EXPENSES", ledger),
        ):
            proposal = agent_eval._candidate(
                task["question"], shared, arm == "three_agents"
            )
        candidates[arm] = {
            "agent": proposal,
            "agent_ms": round((perf_counter() - start) * 1000, 3),
            "evidence_digest": inputs_digest,
        }
    return {
        "case_id": task["case_id"],
        "pool_digest": pool_digest,
        "retrieval": observations,
        "candidates": candidates,
    }


def _make_export(task, pin, prompt, sources, observed):
    # The proposed packets are reviewed individually, separately from these source checks.
    words = {w for w in terms(prompt) if len(w) > 1}
    chosen = []
    for hit in observed["retrieval"]["rerank"]["hits"]:
        name, loc, txt = hit["filename"], hit["locator"], hit["text"]
        # Never pad the packet with unrelated rows or unverified OCR data.
        if (
            not hit["requires_review"]
            and (name, loc, txt) in sources
            and len(words.intersection(terms(txt))) >= 2
        ):
            chosen.append({"document": name, "locator": loc, "text": txt})
            if len(chosen) == 3:
                break
    if not _document_task(task):
        chosen = []
    return formal._packet(task, pin, prompt, sources, chosen)


def _document_task(task):
    q = task["question"]
    plan = agents.plan(q, {}, {})
    if plan["report"] or (plan["leave"] and not plan["policy"]):
        return False
    return bool(plan["branches"]) and not (
        plan["other"] and not any(sep in q for sep in ("？", "。", "，"))
    )


def _citation_ids(record, primary="ref", multiple="refs"):
    """Older snapshots carry only the primary citation."""
    first = record[primary]
    ids = record.get(multiple, [first] if first is not None else [])
    require(
        isinstance(ids, list)
        and all(isinstance(i, str) for i in ids)
        and len(set(ids)) == len(ids)
        and first == (ids[0] if ids else None)
    )
    return ids


def _diagnostic(obs, label, groups):
    for mode in MODES:
        row = obs["retrieval"][mode]
        row["ranking"] = rank_metrics(groups, row["hits"])
    hits = obs["retrieval"]["rerank"]["hits"]
    expected = [
        {k: v for k, v in call.items() if k != "mock_result"}
        for call in label["expected_calls"]
    ]
    for arm in ARMS:
        row = obs["candidates"][arm]
        agent = row["agent"]
        row["intent_match"] = (
            agent["action"] == label["expected_action"]
            and agent["proposed_calls"] == expected
        )
        for stage, key in (("draft", "draft_match"), ("candidate", "fact_match")):
            row[key] = (
                all(
                    normalize(f) in normalize(agent[stage])
                    for f in label["expected_facts"]
                )
                if label["answer_eligible"]
                else None
            )
        refs = _citation_ids(agent)
        cited = [r for i, r in enumerate(hits, 1) if f"E{i}" in refs]
        row["citation_match"] = (
            rank_metrics(groups, cited)["complete"] if groups else None
        )


def _reference_ids(docs, tools):
    ids = set()
    for prefix, sources in (("E", docs), ("T", tools)):
        require(isinstance(sources, list))
        for source in sources:
            require(
                isinstance(source, dict)
                and isinstance(source.get("id"), str)
                and re.fullmatch(prefix + "[1-9][0-9]*", source["id"])
                and source["id"] not in ids
                and isinstance(source.get("text"), str)
                and source["text"].strip()
                and (prefix != "T" or source.keys() == {"id", "text"})
            )
            ids.add(source["id"])
    return ids


def _blind_material(row):
    docs = [
        {
            "id": f"E{i}",
            "document": r["filename"],
            "locator": r["locator"],
            "text": r["text"],
        }
        for i, r in enumerate(row["retrieval"]["rerank"]["hits"], 1)
    ]
    candidates = {arm: row["candidates"][arm]["agent"] for arm in ARMS}
    tools = candidates[ARMS[0]].get("tool_references", [])
    require(tools == candidates[ARMS[1]].get("tool_references", []))
    available = _reference_ids(docs, tools)
    choices = {}
    for arm, candidate in candidates.items():
        ids = _citation_ids(candidate)
        require(set(ids) <= available)
        choices[arm] = {
            "text": candidate["candidate"],
            "citation": candidate["ref"],
            "citation_ids": ids.copy(),
        }
    return docs, [tool.copy() for tool in tools], choices


def _blind(tasks, observations):
    # Exactly half of the left slots go to each arm. Keep the map away from both reviewers.
    left = [0, 1] * (len(tasks) // 2)
    secrets.SystemRandom().shuffle(left)
    blinded = []
    mapping = {}
    for item, row, first in zip(tasks, observations, left, strict=True):
        require(item["case_id"] == row["case_id"])
        docs, tools, choices = _blind_material(row)
        options = []
        for arm in (ARMS[first], ARMS[1 - first]):
            code = secrets.token_hex(16)
            options.append({"code": code, **choices[arm]})
            mapping[code] = {"case_id": item["case_id"], "arm": arm}
        blinded.append(
            {**item, "references": docs, "tool_references": tools, "choices": options}
        )
    return blinded, mapping


def _stats(observations):
    stats = {}
    for mode in MODES:
        rows = [
            x["retrieval"][mode]
            for x in observations
            if x["retrieval"][mode]["ranking"]
        ]
        stats[mode] = {
            "n": len(rows),
            "recall_at_5": sum(x["ranking"]["recall_at_5"] for x in rows) / len(rows),
            "p95_ms": percentile_ms([x["elapsed_ms"] for x in rows]),
            "fallback": sum(x["fallback"] for x in rows),
        }
    left, right = (
        [{**o["candidates"][arm], "case_id": o["case_id"]} for o in observations]
        for arm in ARMS
    )
    return {
        "retrieval": stats,
        "single": agent_eval.summary(left),
        "collaborative": agent_eval.summary(right),
        "paired": agent_eval.paired(
            left, right, {"case_ids": [o["case_id"] for o in observations]}
        ),
    }


def run_trial(folder, pin, target, approval, result):
    review = formal._authorize(folder, pin, approval)
    require(not target.exists() and not target.is_symlink())
    tasks = formal.read_inputs(folder, pin)
    docs = formal.read_documents(folder, pin)
    ledger = formal._ledger(folder, pin)
    prompts = formal._projection_tasks(folder, pin)
    sources = formal._source_map(docs)
    with isolated._local_library(docs) as conn:
        observations = [_observe(conn, t, ledger) for t in tasks]
        packets = [
            _make_export(t, pin, prompts[t["case_id"]], sources, o)
            for t, o in zip(tasks, observations, strict=True)
        ]
        blind, key = _blind(tasks, observations)
        # No candidate or egress proposal is ever constructed with gold labels in scope.
        labels = formal._labels(folder, pin)
        bound = isolated._bind(conn, labels)
        for o, label in zip(observations, labels, strict=True):
            require(o["case_id"] == label["case_id"])
            _diagnostic(o, label, bound[o["case_id"]])
    result.update(
        candidate_revision=review["candidate_revision"],
        approval_digest=digest(review),
        observations_digest=digest(observations),
        blind_digest=digest(blind),
        key_digest=digest(key),
        packets_digest=digest(packets),
        diagnostics=_stats(observations),
        scope="local_replay",
        context="self_contained_scoring_turn",
        external_calls=0,
        actual_tool_calls=0,
        published=False,
        embedding=embedding_profile(),
        reranker=reranker_profile(),
        formal_status="unverified",
    )
    target.mkdir(exist_ok=False)
    for name, data in (
        ("observations.json", observations),
        ("packets.json", packets),
        ("blind.json", blind),
        ("key.json", key),
        ("summary.json", result),
    ):
        write(target, name, data)
