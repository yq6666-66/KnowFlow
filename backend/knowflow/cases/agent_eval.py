"""Local, isolated candidate replay. No publication, network or tool execution."""

from collections import Counter
from time import perf_counter

from fastapi import HTTPException

from .. import agents, passages
from ..db import digest
from .benchmark import REVISION, benchmark, resolve_calls
from .model_eval import approved_evidence
from .scoring import normalize, rank_metrics

POLICY = "grounded-replay-v3"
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


def _business(p, hits):
    """Simulate the demo account's read-only replies, never the signed MCP receipt."""
    if p["other"]:
        return "reject", [], {}
    as_of = p["as_of"]
    calls, values = [], {}

    def replay(key, name, args, value):
        when = agents.today().isoformat() if key == "leave" else as_of
        calls.append(
            {"name": name, "subject": "self", "arguments": {"as_of": when, **args}}
        )
        values[key] = {
            "tool_call_id": f"fixture-{key}",
            "record_ref": f"simulated-{key}",
            "as_of": when,
            **value,
        }

    if agents.grade_needed(p, hits):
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
        from ..business import EXPENSES, _expenses_in_period

        interval = p["quarter"]
        records = _expenses_in_period(EXPENSES, interval["start"], interval["end"])
        totals = Counter()
        grouped = Counter()
        for day, city, currency, amount in records:
            totals[currency] += amount
            grouped[
                day[:7] if interval.get("group_by") == "month" else city, currency
            ] += amount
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


def _tool_evidence(tools, calls):
    """The same synthetic result is visible to both arms. No database IDs or labels."""
    refs = []
    receipts = {}
    for i, (value, call) in enumerate(zip(tools.values(), calls, strict=True), 1):
        handle = value["tool_call_id"]
        proof = {k: v for k, v in value.items() if k != "tool_call_id"}
        receipts[handle] = {
            "tool": call["name"],
            "fresh": True,
            "args_digest": digest(call["arguments"]),
            "result_digest": digest(proof),
            "receipt_ref": value["record_ref"],
            "tool_call_id": handle,
        }
        if "grade" in value:
            body = f"本人差旅等级为 {value['grade']} 级。"
        elif "balance" in value:
            body = f"本人年假余额为 {value['balance']} {value['unit']}。"
        else:
            totals = "、".join(
                f"{n} {unit}" for unit, n in value["totals_by_currency"].items()
            )
            groups = "、".join(
                f"{g['label']} {g['amount']} {g['currency']}" for g in value["groups"]
            )
            body = (
                f"本人差旅支出，{value['start']} 至 {value['end']}（不含结束日），"
                f"{value['record_count']} 笔，合计 {totals or '无支出'}。分组 {groups or '无'}。"
            )
        refs.append({"id": f"T{i}", "text": f"模拟业务查询（{value['as_of']}）{body}"})
    return refs, receipts


def _candidate(question, hits, collaborative):
    """Local simulation only: no provider, live tool, database writes or publication."""
    p = agents.plan(question, {}, {})
    # Synthetic snapshots are self-contained. The local replay context is not
    # an accessible knowledge base and never feeds dispatch or authorization.
    rows = [{**r, "kb_id": "simulation", "chunk_id": r["evidence_id"]} for r in hits]
    action, calls, tools = _business(p, rows)
    tool_refs, receipts = _tool_evidence(tools, calls)
    handles = {
        v["tool_call_id"]: r["id"]
        for v, r in zip(tools.values(), tool_refs, strict=True)
    }
    catalog = {r["chunk_id"]: r for r in rows}
    tool_claims, pending = agents.propose(p, rows, tools, local_quotes=False)
    claims = [c for c in tool_claims if c["key"] != "excerpt"]
    reasons = []
    conflict = any("冲突" in message for message in pending)
    if not conflict and not any(c["chunk"] for c in claims) and not p.get("grade_rule"):
        matches, conflict = passages.select(p, rows)
        if p["limit"]:
            matches = []
        for i, row in enumerate(matches, 1):
            claims.append(
                {
                    "key": f"local_quote_{i}",
                    "chunk": row["chunk_id"],
                    "tool": None,
                    "proof": None,
                    "report": None,
                    "text": "原文摘录：" + row["text"],
                }
            )
    if conflict:
        reasons.append("conflict")
    if p.get("grade_rule") and not any(c["key"] == "grade_rule" for c in claims):
        reasons.append("source")
    if p["limit"] and not any(c["key"] == "limit" for c in claims):
        reasons.append("source")

    def render(kept):
        refs = []
        lines = []
        for c in kept:
            if c["key"] == "report":
                from ..claim_binding import _tool_text

                lines.append(_tool_text("report", c["report"]))
            else:
                lines.append(c["text"])
            refs.extend(
                x for x in (c["chunk"], handles.get(c["tool"])) if x and x not in refs
            )
        if action == "reject":
            lines.append("不提供他人的业务记录或代办操作。")
        if conflict:
            lines.append("资料存在冲突或适用范围不明，无法确定唯一结论。")
        if not lines:
            lines.append("缺少可核实的依据，请补充必要条件。")
        return "\n".join(lines), refs

    draft, draft_refs = render(claims)
    kept = []
    for c in claims:
        if (
            collaborative
            and agents.review(p, c, catalog.get(c["chunk"]), receipts.get(c["tool"]))
            is not True
        ):
            reasons.append("tool" if c["tool"] else "source")
        else:
            kept.append(c)
    final, refs = render(kept)
    return {
        "draft": draft,
        "action": action,
        "proposed_calls": calls,
        "draft_ref": next(iter(draft_refs), None),
        "draft_refs": draft_refs,
        "review": (
            "withheld"
            if reasons and not kept
            else "filtered"
            if reasons
            else "accepted"
        )
        if collaborative
        else None,
        "issues": list(dict.fromkeys(reasons)) if collaborative else [],
        "revisions": 0,
        "candidate": final,
        "ref": next(iter(refs), None),
        "refs": refs,
        "tool_references": tool_refs,
    }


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
        cited = [row for row in documents if row["evidence_id"] in candidate["refs"]]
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
