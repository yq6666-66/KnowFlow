"""Retrieval and model experiments never enter the chat publication path."""

from __future__ import annotations

import logging
from collections import Counter
from datetime import date
from time import perf_counter

from psycopg.types.json import Jsonb

from ..db import allowed, db, scope_revision, uid
from ..retrieval import (
    DEFAULT_POOL,
    RRF_K,
    embedding_profile,
    rerank_candidates,
    reranker_profile,
    search,
    today,
    visible_versions,
)
from . import agent_eval, model_eval
from .benchmark import REVISION, benchmark
from .scoring import rank_metrics, summarize
from .store import evaluator

VARIANTS = {
    "retrieval": ("keyword", "vector", "hybrid"),
    "rerank": ("hybrid", "rerank"),
    "single": ("rerank",),
    "agents": ("one_agent", "three_agents"),
    "models": ("primary_model", "secondary_model"),
}
_KBS = ["eval", "travel", "it", "hr"]
_RANK_FIELDS = (
    "chunk_id",
    "version_id",
    "build_id",
    "kb_id",
    "keyword_rank",
    "vector_rank",
    "rrf_score",
    "fusion_rank",
    "rerank_score",
    "final_rank",
    "reranker",
)
_log = logging.getLogger(__name__)


def snapshot(conn, actor, revision):
    kb_ids = (
        ["eval"]
        if revision == REVISION
        else [kb for kb in _KBS if allowed(conn, actor, kb)]
    )
    when = today()
    versions = visible_versions(conn, actor, kb_ids, when)
    return {
        "actor": actor,
        "scope_revision": scope_revision(conn),
        "as_of": when.isoformat(),
        "dataset_revision": revision,
        "kb_ids": kb_ids,
        "k": 5,
        "rrf_k": RRF_K,
        "pool_limit": DEFAULT_POOL,
        "embedding_profile": embedding_profile(),
        "reranker_profile": reranker_profile(),
        "versions": [
            {
                key: row[key]
                for key in (
                    "kb_id",
                    "document_id",
                    "version_id",
                    "build_id",
                    "generation",
                    "embedding_profile",
                )
            }
            for row in versions
        ],
        "scoring": "groups-v1",
        "cache": "off",
        "scope": "local_retrieval",
        "generator": None,
        "token_usage": None,
        "cost": None,
    }


def _bind_sources(conn, config, cases):
    """Resolve annotations outside search, once against the frozen releases.

    Synthetic terms may identify multiple interchangeable authorized chunks. Never
    consider the absence of a reference in a changed corpus a proven retrieval miss.
    """
    builds = [v["build_id"] for v in config["versions"]]
    refs = conn.execute(
        """
        SELECT chunk_id,version_id,locator,text FROM chunks
        WHERE build_id=ANY(%s) AND NOT requires_review ORDER BY chunk_id
    """,
        (builds,),
    ).fetchall()
    result = {}
    for case in cases:
        labels = []
        for group in case["groups"]:
            matches = [
                [
                    {
                        "chunk_id": row["chunk_id"],
                        "version_id": row["version_id"],
                        "locator": row["locator"],
                    }
                ]
                for row in refs
                if rank_metrics([group], [row])["complete"]
            ]
            if matches:
                labels.append({"id": group["id"], "alternatives": matches})
        if len(labels) == len(case["groups"]):
            result[case["case_id"]] = labels
    return result


def _base(case):
    return {
        key: case[key]
        for key in (
            "case_id",
            "retrieval_eligible",
            "answer_eligible",
            "expected_action",
        )
    }


def _observation(case, groups=None, hits=None, elapsed_ms=None, reason=None, pool=None):
    ranking = rank_metrics(groups, hits) if groups else None
    status = (
        "unverified" if not ranking else "passed" if ranking["complete"] else "failed"
    )
    reason = (
        reason
        or {
            "unverified": "此题不计检索，未执行生成与工具评测。",
            "passed": "首轮前五已覆盖全部标准证据组。",
            "failed": "首轮前五未集齐标准证据组。",
        }[status]
    )
    return {
        **_base(case),
        "status": status,
        "reason": reason,
        "ranking": ranking,
        "recall_at_5": ranking["recall_at_5"] if ranking else None,
        "elapsed_ms": elapsed_ms,
        "hits": [{key: row.get(key) for key in _RANK_FIELDS} for row in hits or []],
        "candidate_ids": [row["chunk_id"] for row in pool or []],
        "source_groups": groups,
    }


def _measure(conn, config, case, groups, variants):
    if not case["retrieval_eligible"]:
        return {v: _observation(case) for v in variants}
    if not groups:
        return {
            v: _observation(case, reason="已授权快照中找不到完整标准证据，待核对。")
            for v in variants
        }
    actor, question = config["actor"], case["question"]
    when = date.fromisoformat(config["as_of"])
    results, shared, shared_ms = {}, None, 0
    for variant in variants:
        mode = "hybrid" if variant == "rerank" else variant
        if mode != "keyword" and any(
            v["embedding_profile"] != config["embedding_profile"]
            for v in config["versions"]
        ):
            results[variant] = _observation(case, reason="索引与当前向量模型不匹配。")
            continue
        if mode != "hybrid" or shared is None:
            start = perf_counter()
            pool = search(
                conn,
                actor,
                question,
                kb_ids=config["kb_ids"],
                limit=config["pool_limit"],
                mode=mode,
                rerank=False,
                as_of=when,
            )
            ms = (perf_counter() - start) * 1000
            if mode == "hybrid":
                shared, shared_ms = pool, ms
        else:
            pool, ms = shared, shared_ms
        hits, reason, extra = pool[:5], None, None
        if variant == "rerank":
            start = perf_counter()
            hits = rerank_candidates(conn, actor, question, pool, limit=5, as_of=when)
            extra = (perf_counter() - start) * 1000
            ms += extra
            if config["reranker_profile"] == "rrf-only" or any(
                row["reranker"] in {"rrf-only", "rrf-fallback"} for row in hits
            ):
                reason = "重排不可用，按实际融合前五计分，无法验证重排收益。"
        results[variant] = {
            **_observation(case, groups, hits, ms, reason, pool),
            "degraded": reason is not None,
            "rerank_ms": extra,
        }
    return results


def _summary(cases, observations, config=None, variant=None):
    by_case = {obs["case_id"]: obs for obs in observations}
    results = [by_case.get(c["case_id"], _base(c)) for c in cases]
    summary = {
        **summarize(results),
        "degraded": sum(bool(r.get("degraded")) for r in results),
        "latency_scope": "retrieval_only",
        "cost": None,
        "token_usage": None,
        "diagnostic_only": True,
    }
    if config and "model_plan" in config:
        summary.update(model_eval.summary(observations, config, variant))
    if config and "agent_plan" in config:
        summary.update(agent_eval.summary(observations))
    return summary


def enqueue(
    conn, actor, dataset_revision, experiment, cases, *, limit=3, confirmed=False
):
    comparison_id = uid()
    config = snapshot(conn, actor, dataset_revision)
    if experiment == "agents":
        config.update(
            scope="local_agent_replay",
            generator="extractive",
            agent_plan=agent_eval.plan(dataset_revision, cases),
        )
    if experiment == "models":
        config["model_plan"] = model_eval.plan(
            dataset_revision, cases, limit, confirmed
        )
        config.update(scope="synthetic_documents", generator="deepseek")
    ids = {}
    for position, variant in enumerate(VARIANTS[experiment]):
        ids[variant] = uid()
        initial = _summary(cases, [], config, variant)
        conn.execute(
            """
            INSERT INTO evaluation_runs(run_id,comparison_id,position,dataset_revision,
              experiment,variant,actor_id,config_snapshot,status,case_count,summary)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'queued',%s,%s)
        """,
            (
                ids[variant],
                comparison_id,
                position,
                dataset_revision,
                experiment,
                variant,
                actor,
                Jsonb(config),
                len(cases),
                Jsonb(initial),
            ),
        )
    return {
        "comparison_id": comparison_id,
        "run_id": ids[VARIANTS[experiment][-1]],
        "status": "queued",
        "run_ids": ids,
    }


def _check(conn, config):
    if not evaluator(conn, config["actor"]):
        raise _SnapshotChanged
    current = snapshot(conn, config["actor"], config["dataset_revision"])
    if "agent_plan" in config:
        current.update(
            scope="local_agent_replay",
            generator="extractive",
            agent_plan=agent_eval.plan(config["dataset_revision"], benchmark()),
        )
    if plan := config.get("model_plan"):
        if plan["enabled"] and plan["prompt_version"] != model_eval.prompt_version():
            raise _SnapshotChanged
        current.update(
            model_plan=plan, scope="synthetic_documents", generator="deepseek"
        )
    if current != config:
        raise _SnapshotChanged


class _SnapshotChanged(Exception):
    pass


def _finish(conn, row, cases, results, status, reason):
    conn.execute(
        """
        UPDATE evaluation_runs SET status=%s,reason=%s,summary=%s,finished_at=now()
        WHERE run_id=%s AND status='running'
    """,
        (
            status,
            reason,
            Jsonb(_summary(cases, results, row["config_snapshot"], row["variant"])),
            row["run_id"],
        ),
    )


def _save(conn, row, cases, case, observations, result):
    conn.execute(
        """INSERT INTO case_results(run_id,case_id,scored_turn,result)
           VALUES (%s,%s,%s,%s)""",
        (row["run_id"], case["case_id"], case["scoring_turn"], Jsonb(result)),
    )
    observations.append(result)
    summary = _summary(cases, observations, row["config_snapshot"], row["variant"])
    if not conn.execute(
        """UPDATE evaluation_runs SET completed=completed+1,summary=%s,updated_at=now()
            WHERE run_id=%s AND status='running' RETURNING run_id""",
        (Jsonb(summary), row["run_id"]),
    ).fetchone():
        raise _SnapshotChanged


def _model_cases(rows, cases, sources):
    """A pair shares one ordered evidence bundle. No HTTP call holds a DB transaction."""
    config = rows[0]["config_snapshot"]
    plan = config["model_plan"]
    selected = plan["case_ids"]
    if (
        cases != benchmark()
        or len(rows) != 2
        or any(r["config_snapshot"] != config for r in rows)
    ):
        raise _SnapshotChanged
    measured = {r["variant"]: [] for r in rows}
    labels = {c["case_id"]: c for c in cases}
    ordered = [labels[k] for k in selected] + [
        c for c in cases if c["case_id"] not in selected
    ]
    for case in ordered:
        chosen = case["case_id"] in selected
        reason = "本题未纳入本次模型实验。"
        evidence = None
        if chosen and plan["enabled"]:
            with db() as conn:
                _check(conn, config)
                base = _measure(
                    conn, config, case, sources.get(case["case_id"]), ["hybrid"]
                )["hybrid"]
                evidence = model_eval.prepare(conn, config, case, base)
                reason = "缺少获准的完整合成证据或索引不匹配，未发送。"
        elif chosen:
            reason = "未确认外发或生成服务不可用，未发送。"
        for row in rows:
            if evidence:
                with db() as conn:
                    _check(conn, config)
                    if not conn.execute(
                        "SELECT 1 FROM evaluation_runs WHERE run_id=%s AND status='running'",
                        (row["run_id"],),
                    ).fetchone():
                        raise _SnapshotChanged
                result = model_eval.observe(row, config, case, evidence, base)
            else:
                result = {**_observation(case, reason=reason), "selected": chosen}
            with db() as conn:
                conn.execute("SELECT version FROM policy_state WHERE id=1 FOR SHARE")
                _check(conn, config)
                _save(conn, row, cases, case, measured[row["variant"]], result)

    with db() as conn:
        _check(conn, config)
        for row in rows:
            observations = measured[row["variant"]]
            stats = model_eval.summary(observations, config, row["variant"])
            reason = (
                "仅对选定合成文档题进行模型诊断，事实短语及引用组命中不等于独立复核。"
            )
            if stats["missing"]:
                reason = "生成结果不完整，未测、失败、预算不足及模型不符均不计通过。"
            _finish(
                conn,
                row,
                cases,
                observations,
                "unverified" if stats["missing"] else "completed",
                reason,
            )


def _agent_cases(rows, cases, sources):
    config = rows[0]["config_snapshot"]
    if (
        cases != benchmark()
        or not config.get("agent_plan")
        or tuple(r["variant"] for r in rows) != VARIANTS["agents"]
        or any(r["config_snapshot"] != config for r in rows)
    ):
        raise _SnapshotChanged
    measured = {r["variant"]: [] for r in rows}
    for case in cases:
        with db() as conn:
            _check(conn, config)
            # Retrieve every question, including negative controls. Eligibility
            # labels must not determine the evidence passed to either candidate.
            start = perf_counter()
            hits = search(
                conn,
                config["actor"],
                case["question"],
                kb_ids=config["kb_ids"],
                limit=5,
                mode="hybrid",
                rerank=False,
                as_of=date.fromisoformat(config["as_of"]),
            )
            elapsed = (perf_counter() - start) * 1000
            base = _observation(case, sources.get(case["case_id"]), hits, elapsed)
            results = {
                r["variant"]: agent_eval.observe(
                    case, hits, base, r["variant"], config["as_of"]
                )
                for r in rows
            }
            conn.execute("SELECT version FROM policy_state WHERE id=1 FOR SHARE")
            _check(conn, config)
            for r in rows:
                key = r["variant"]
                _save(conn, r, cases, case, measured[key], results[key])

    with db() as conn:
        _check(conn, config)
        for r in rows:
            observations = measured[r["variant"]]
            missing = any(
                not row.get("agent")
                or (row["retrieval_eligible"] and row["ranking"] is None)
                for row in observations
            )
            _finish(
                conn,
                r,
                cases,
                observations,
                "unverified" if missing else "completed",
                "部分合成证据缺失，未完成全量对照。"
                if missing
                else "本地抽取与模拟工具回放。未外发、未发布，不计入正式验收。",
            )


def execute(comparison_id):
    """One runner claims the group. A failed transaction never produces a synthetic zero."""
    try:
        _run(comparison_id)
    except Exception as exc:  # noqa: BLE001 - background task must close interrupted runs
        if isinstance(exc, _SnapshotChanged):
            reason = "权限、索引、模型或基准日变化，本次运行中止。请新建运行。"
        else:
            reason = "评测任务中断，已完成的记录保留，未执行部分缺证。"
            _log.error("Evaluation %s stopped: %s", comparison_id, type(exc).__name__)
        with db() as conn:
            conn.execute(
                """
                UPDATE evaluation_runs SET status='failed',reason=%s,finished_at=now()
                WHERE comparison_id=%s AND status IN ('queued','running')
            """,
                (reason, comparison_id),
            )


def _run(comparison_id):
    with db() as conn:
        rows = conn.execute(
            """
            UPDATE evaluation_runs SET status='running',started_at=now()
            WHERE comparison_id=%s AND status='queued'
            RETURNING run_id,variant,experiment,config_snapshot,position,dataset_revision
        """,
            (comparison_id,),
        ).fetchall()
        if not rows:
            return
        rows.sort(key=lambda r: r["position"])
        config = rows[0]["config_snapshot"]
        experiment = rows[0]["experiment"]
        cases = conn.execute(
            """
            SELECT cases FROM dataset_versions WHERE dataset_revision=%s
        """,
            (rows[0]["dataset_revision"],),
        ).fetchone()["cases"]
    with db() as conn:
        _check(conn, config)
        sources = _bind_sources(conn, config, cases)
    if experiment == "agents":
        _agent_cases(rows, cases, sources)
        return
    if experiment == "models":
        _model_cases(rows, cases, sources)
        return
    variants = [row["variant"] for row in rows]
    measured = {v: [] for v in variants}
    for case in cases:
        with db() as conn:
            _check(conn, config)
            results = _measure(
                conn, config, case, sources.get(case["case_id"]), variants
            )
            conn.execute("SELECT version FROM policy_state WHERE id=1 FOR SHARE")
            _check(conn, config)
            for row in rows:
                variant = row["variant"]
                _save(conn, row, cases, case, measured[variant], results[variant])
    with db() as conn:
        _check(conn, config)
        for row in rows:
            results = measured[row["variant"]]
            missing = any(
                r["retrieval_eligible"] and r["ranking"] is None for r in results
            )
            reason = "仅限本地检索诊断。生成、工具、安全与独立复核未验证。"
            if missing:
                reason = "存在缺证题，完整检索指标未验证。"
            elif any(r.get("degraded") for r in results):
                reason = "重排降级，实际融合结果仅供诊断。"
            _finish(
                conn,
                row,
                cases,
                results,
                "unverified" if missing else "completed",
                reason,
            )


def paired(left, right, *, rerank=False):
    """Compare predeclared variants; report partial evidence but never extrapolate."""
    by_id = {r["case_id"]: r for r in right}
    diffs, extra_ms = [], []
    counts = Counter()
    eligible = [r for r in left if r["retrieval_eligible"]]
    for before in eligible:
        after = by_id.get(before["case_id"])
        if not after or any(
            r.get("ranking") is None or r.get("degraded") for r in (before, after)
        ):
            continue
        if rerank and before["candidate_ids"] != after["candidate_ids"]:
            continue
        diff = after["recall_at_5"] - before["recall_at_5"]
        diffs.append(diff)
        counts[
            "improved" if diff > 0 else "regressed" if diff < 0 else "unchanged"
        ] += 1
        if rerank and after.get("rerank_ms") is not None:
            extra_ms.append(after["rerank_ms"])
    complete = bool(diffs) and len(diffs) == len(eligible)
    return {
        "expected": len(eligible),
        "matched": len(diffs),
        "delta": sum(diffs) / len(diffs) if complete else None,
        "mean_rerank_ms": sum(extra_ms) / len(extra_ms)
        if complete and len(extra_ms) == len(diffs)
        else None,
        "improved": counts["improved"],
        "regressed": counts["regressed"],
        "unchanged": counts["unchanged"],
        "reason": None
        if complete
        else "存在缺证、降级、未完成或候选池不一致，无法完整配对。",
    }
