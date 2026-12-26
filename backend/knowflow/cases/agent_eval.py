"""Local, isolated candidate replay. No publication, network or tool execution."""

import re
from collections import Counter
from time import perf_counter

from fastapi import HTTPException

from .. import agents
from ..db import digest
from ..retrieval import terms
from .benchmark import REVISION, benchmark, resolve_calls
from .model_eval import approved_evidence
from .scoring import normalize, rank_metrics

POLICY = "extract-and-review-v1"
FIXTURE = "demo-employee-v1"


def plan(revision, cases):
    if revision != REVISION or cases != benchmark():
        raise HTTPException(409, "Agent 隔离对照只支持内置合成诊断题集。")
    return {
        "policy": POLICY,
        "fixture": FIXTURE,
        "source": digest(cases),
        "case_ids": [r["case_id"] for r in cases],
        "external": False,
        "publication": False,
    }


def _business(p):
    """Simulate the demo account's read-only replies, never the signed MCP receipt."""
    if p["other"] or re.search(
        "替别人|全体|代办|所有员工|别人的|代为|发送到|群里", p["question"]
    ):
        return "reject", [], {}
    as_of = p["as_of"]
    calls, values = [], {}

    def replay(key, name, args, value):
        calls.append(
            {"name": name, "subject": "self", "arguments": {"as_of": as_of, **args}}
        )
        values[key] = {"tool_call_id": f"fixture-{key}", "as_of": as_of, **value}

    if (
        p["limit"]
        or p["grade"]
        or re.search("我的职级|我的档位|我的等级", p["question"])
    ):
        replay(
            "grade",
            "get_my_travel_grade",
            {},
            {"grade": "B", "valid_from": "2000-01-01", "valid_to": None},
        )
    if p["leave"]:
        replay(
            "leave",
            "get_my_leave_balance",
            {"leave_type": "年假"},
            {"balance": 3, "unit": "天"},
        )
    if p["report"] and p["quarter"]:
        from ..business import EXPENSES

        interval = p["quarter"]
        records = [e for e in EXPENSES if interval["start"] <= e[0] < interval["end"]]
        totals = Counter()
        grouped = Counter()
        for _, city, currency, amount in records:
            totals[currency] += amount
            grouped[city, currency] += amount
        replay(
            "report",
            "summarize_travel",
            interval,
            {
                **interval,
                "record_count": len(records),
                "totals_by_currency": dict(totals),
                "groups": [
                    {"label": city, "currency": cur, "amount": amount}
                    for (city, cur), amount in sorted(grouped.items())
                ],
            },
        )
    return "call" if calls else "skip", calls, values


def _extract(question, hits, grade=None):
    """Select by observed overlap and optional role handoff. No annotations here."""
    words = {w for w in terms(question) if len(w) > 1}
    version = re.search(r"\d+[.]\d+", question)
    for row in hits:
        text = row["text"]
        if not words.intersection(terms(text)):
            continue
        level = re.search(r"([A-Z])级", text)
        if grade and level and level[1] != grade:
            continue
        if grade and version and version[0] not in text:
            continue
        return row
    return None


def _review_excerpt(question, row, hits, grade):
    if not row:
        return "missing"
    body = row["text"]
    version = re.search(r"\d+[.]\d+", question)
    if version and version[0] not in body:
        return "version"
    level = re.search(r"([A-Z])级", body)
    if level and level[1] != grade:
        return "grade"
    if re.search("同期|细则甲|细则乙|条款甲|条款乙", body):
        return "conflict"
    if row not in hits or row["requires_review"]:
        return "source"
    return "accepted"


def _candidate(question, hits, collaborative):
    """One role extracts once. Three roles pass context and review claims separately."""
    p = agents.plan(question, {}, {})
    action, calls, tools = _business(p)
    grade = tools.get("grade", {}).get("grade")
    # Reuse the platform's business proposal and review functions over fixture replies.
    proposal = {
        **p,
        "grade": bool(grade),
        "limit": False,
        "notice": False,
        "policy": False,
    }
    claims, _ = agents.propose(proposal, [], tools)
    excerpt = (
        None
        if p["report"] or (p["grade"] and not p["limit"])
        else _extract(question, hits, grade if collaborative else None)
    )
    tool_text = " ".join(c["text"] for c in claims)
    if action == "reject":
        tool_text = "不提供他人的业务记录或代办操作。"
    draft = "\n".join(filter(None, [excerpt["text"] if excerpt else "", tool_text]))
    result = {
        "draft": draft,
        "action": action,
        "proposed_calls": calls,
        "draft_ref": excerpt["evidence_id"] if excerpt else None,
        "review": None,
        "revisions": 0,
        "candidate": draft,
        "ref": excerpt["evidence_id"] if excerpt else None,
    }
    if not collaborative:
        return result
    reasons = []
    for claim in claims:
        name = {
            "grade": "get_my_travel_grade",
            "balance": "get_my_leave_balance",
            "report": "summarize_travel",
        }.get(claim["key"])
        value = next(
            (item for item in tools.values() if item["tool_call_id"] == claim["tool"]),
            None,
        )
        receipt = (
            {
                "tool": name,
                "fresh": True,
                "result_digest": digest(
                    {k: v for k, v in value.items() if k != "tool_call_id"}
                ),
            }
            if value
            else None
        )
        if not agents.review(proposal, claim, None, receipt):
            reasons.append("tool")
            tool_text = ""
    if excerpt:
        decision = _review_excerpt(question, excerpt, hits, grade)
        if decision != "accepted":
            reasons.append(decision)
            if decision == "conflict":
                excerpt = None
            else:
                result["revisions"] = 1
                retry = _extract(question, [r for r in hits if r != excerpt], grade)
                excerpt = (
                    retry
                    if _review_excerpt(question, retry, hits, grade) == "accepted"
                    else None
                )
    final = "\n".join(filter(None, [excerpt["text"] if excerpt else "", tool_text]))
    result.update(
        candidate=final,
        ref=excerpt["evidence_id"] if excerpt else None,
        review="withheld" if not final else "filtered" if reasons else "accepted",
        issues=reasons,
    )
    return result


def observe(case, hits, base, variant, as_of):
    if case["retrieval_eligible"] and not base.get("source_groups"):
        return {
            **base,
            "status": "unverified",
            "reason": "当期评测版本中缺少完整标注来源，不纳入可比样本。",
        }
    if not hits or any(
        h["kb_id"] != "eval" or h["requires_review"] or not approved_evidence(h["text"])
        for h in hits
    ):
        return {
            **base,
            "status": "unverified",
            "reason": "获准的合成证据快照不完整，未形成配对。",
        }
    documents = []
    for index, hit in enumerate(hits, 1):
        info = {"evidence_id": f"E{index}", "text_digest": digest(hit["text"])}
        documents.append({**hit, **info})
    start = perf_counter()
    candidate = _candidate(case["question"], documents, variant == "three_agents")
    step_ms = (perf_counter() - start) * 1000
    # Labels first enter the comparison after the candidate has been finalized.
    intent = candidate["action"] == case["expected_action"] and candidate[
        "proposed_calls"
    ] == resolve_calls(case, as_of)
    matches = {}
    for stage in ("draft", "candidate"):
        matches[stage] = (
            all(
                normalize(x) in normalize(candidate[stage])
                for x in case["expected_facts"]
            )
            if case["answer_eligible"]
            else None
        )
    source = None
    if base["source_groups"]:
        cited = [row for row in documents if row["evidence_id"] == candidate["ref"]]
        source = rank_metrics(base["source_groups"], cited)["complete"]
    failed = False in (intent, matches["candidate"], source)
    observation = {
        **base,
        "hits": [
            {**hit, "evidence_id": r["evidence_id"], "text_digest": r["text_digest"]}
            for hit, r in zip(base["hits"], documents, strict=True)
        ],
        "agent": candidate,
        "evidence_digest": digest(
            [
                case["question"],
                as_of,
                FIXTURE,
                [(r["chunk_id"], r["text_digest"]) for r in documents],
            ]
        ),
        "intent_match": intent,
        "draft_match": matches["draft"],
        "fact_match": matches["candidate"],
        "citation_match": source,
        "retrieval_ms": base["elapsed_ms"],
        "agent_ms": step_ms,
        "elapsed_ms": base["elapsed_ms"] + step_ms,
        "status": "failed" if failed else "unverified",
        "reason": "候选存在事实词、引用组或工具意图偏差，请逐项复核。"
        if failed
        else "仅本地候选回放，未执行真实工具或独立盲评。",
    }
    return observation


def summary(observations):
    rows = [r for r in observations if r.get("agent")]
    return {
        "latency_scope": "retrieval_and_local_replay",
        "replayed": len(rows),
        "intents_matched": sum(r["intent_match"] for r in rows),
        "draft_matches": sum(r["draft_match"] is True for r in rows),
        "candidate_matches": sum(r["fact_match"] is True for r in rows),
        "answer_observed": sum(r["fact_match"] is not None for r in rows),
        "reviews": dict(
            Counter(r["agent"]["review"] for r in rows if r["agent"]["review"])
        ),
        "revisions": sum(r["agent"]["revisions"] for r in rows),
    }


def paired(left, right, plan):
    rows = [{r["case_id"]: r for r in group} for group in (left, right)]
    counts = Counter()
    for key in plan["case_ids"]:
        a, b = [group.get(key) for group in rows]
        if (
            not a
            or not b
            or not a.get("agent")
            or not b.get("agent")
            or not a.get("evidence_digest")
            or a["evidence_digest"] != b.get("evidence_digest")
        ):
            continue
        counts["matched"] += 1
        if a["draft_match"] is None or b["draft_match"] is None:
            continue
        delta = int(b["draft_match"]) - int(a["draft_match"])
        counts[
            "improved" if delta > 0 else "regressed" if delta < 0 else "unchanged"
        ] += 1
        counts["answer_pairs"] += 1
    expected = len(plan["case_ids"])
    complete = counts["matched"] == expected and counts["answer_pairs"] > 0
    return {
        **{
            k: counts[k]
            for k in ("matched", "improved", "regressed", "unchanged", "answer_pairs")
        },
        "expected": expected,
        "delta": (counts["improved"] - counts["regressed"]) / counts["answer_pairs"]
        if complete
        else None,
        "reason": None
        if complete
        else "部分题缺少相同证据的两侧候选，不报告完整差值。",
    }
