"""Local CLI only. No web route, publication, model gateway or MCP invocation."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from datetime import UTC, date, datetime
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from ..db import db, digest, init_core
from ..knowledge import init_knowledge, seed_document
from ..retrieval import (
    DEFAULT_POOL,
    embedding_profile,
    rerank_candidates,
    reranker_profile,
    search,
)
from .holdout import require
from .scoring import percentile_ms, rank_metrics


@contextmanager
def _local_library(docs):
    # Never commit the experimental schema, even on success or interruption.
    params = conninfo_to_dict(os.getenv("DATABASE_URL") or "")
    loopback = ("127.0.0.1", "::1", "localhost")
    host = params.get("host") or (os.getenv("PGHOST") if params else "127.0.0.1")
    require(host in loopback)
    require(
        (params.get("hostaddr") or os.getenv("PGHOSTADDR") or "127.0.0.1") in loopback
    )
    require(not (params.get("service") or os.getenv("PGSERVICE")))
    schema = "holdout_" + uuid4().hex
    with (
        TemporaryDirectory() as storage,
        patch.dict(os.environ, {"KF_FILES": storage}),
        db() as conn,
    ):
        require(conn.info.host in loopback)
        with conn.transaction(force_rollback=True):
            require(
                conn.execute(
                    "SELECT 1 FROM pg_extension WHERE extname='vector'"
                ).fetchone()
            )
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            conn.execute(
                sql.SQL("SET LOCAL search_path TO {},public").format(
                    sql.Identifier(schema)
                )
            )
            require(
                conn.execute("SELECT current_schema() AS s").fetchone()["s"] == schema
            )
            init_core(conn)
            init_knowledge(conn)
            for name, data in docs.items():
                seed_document(conn, "eval", name, data, "evaluator")
            yield conn
        require(
            not conn.execute(
                "SELECT 1 FROM pg_namespace WHERE nspname=%s", (schema,)
            ).fetchone()
        )


def _bind(conn, labels):
    chunks = conn.execute("""
        SELECT c.chunk_id,c.locator,c.text,v.filename FROM chunks c
        JOIN index_builds b USING(build_id)
        JOIN document_versions v ON v.version_id=b.version_id
        WHERE NOT c.requires_review
    """).fetchall()
    mapped = {}
    for label in labels:
        groups = []
        for ref in label["groups"]:
            matching = [
                r
                for r in chunks
                if r["filename"] == ref["document"]
                and r["locator"] == ref["locator"]
                and r["text"] == ref["text"]
            ]
            require(len(matching) == 1)
            groups.append(
                {
                    "id": ref["id"],
                    "alternatives": [[{"chunk_id": matching[0]["chunk_id"]}]],
                }
            )
        mapped[label["case_id"]] = groups
    return mapped


def _search(conn, item):
    # Deliberately isolate labels from model and retrieval inputs. The prior
    # turn is not query expansion and does not contribute an extra case.
    query = item["question"]
    when = date.fromisoformat(item["as_of"])
    elapsed = {}
    results = {}
    for mode in ("keyword", "vector", "hybrid"):
        start = perf_counter()
        pool = search(
            conn,
            "evaluator",
            query,
            ["eval"],
            limit=DEFAULT_POOL,
            mode=mode,
            rerank=False,
            as_of=when,
        )
        elapsed[mode] = round((perf_counter() - start) * 1000, 3)
        results[mode] = pool[:5]
    start = perf_counter()
    results["rerank"] = rerank_candidates(
        conn, "evaluator", query, pool, limit=5, as_of=when
    )
    elapsed["rerank"] = round(elapsed["hybrid"] + (perf_counter() - start) * 1000, 3)
    return results, elapsed, digest([r["chunk_id"] for r in pool])


def _score(conn, inputs, bound):
    observations = {name: [] for name in ("keyword", "vector", "hybrid", "rerank")}
    for item in inputs:
        key = item["case_id"]
        if not bound[key]:
            continue
        results, elapsed, pool_digest = _search(conn, item)
        for name, hits in results.items():
            rank = rank_metrics(bound[key], hits)
            assert rank is not None
            observations[name].append(
                {
                    "case_id": key,
                    "elapsed_ms": elapsed[name],
                    **rank,
                    "fallback": name == "rerank"
                    and any(
                        r["reranker"] in ("rrf-only", "rrf-fallback") for r in hits
                    ),
                    "pool_digest": pool_digest
                    if name in ("hybrid", "rerank")
                    else None,
                    "hits": [
                        digest([r["filename"], r["locator"], r["text"]]) for r in hits
                    ],
                }
            )
    return observations


def run(docs, inputs, labels, result, target=None):
    """Only materialize aggregate data and pseudonymous rank evidence to a fresh folder."""
    if target:
        target.mkdir(exist_ok=False)
    result.update(
        embedding=embedding_profile(),
        reranker=reranker_profile(),
        as_of=sorted({i["as_of"] for i in inputs}),
        evaluated_at=datetime.now(UTC).isoformat(),
        scope="isolated_retrieval_only",
        published=False,
        external_calls=0,
        generation_calls=0,
        context="scoring_question_only",
        actor="evaluator",
    )
    with _local_library(docs) as conn:
        bound = _bind(conn, labels)
        result["matched_evidence_groups"] = sum(
            len(groups) for groups in bound.values()
        )
        if not target:
            return
        observations = _score(conn, inputs, bound)
    stats = {}
    for mode, rows in observations.items():
        n = len(rows)
        require(n == result["retrieval"] and n)
        stats[mode] = {
            "n": n,
            "recall_at_5": sum(r["recall_at_5"] for r in rows) / n,
            "mrr_at_5": sum(r["mrr_at_5"] for r in rows) / n,
            "p95_ms": percentile_ms([r["elapsed_ms"] for r in rows]),
            "fallback": sum(r["fallback"] for r in rows),
        }
    result["observations_digest"] = digest(observations)
    result["diagnostics"] = stats
    for filename, content in (("ranks.json", observations), ("summary.json", result)):
        with (target / filename).open("x", encoding="utf-8") as stream:
            json.dump(content, stream, ensure_ascii=False, indent=2)
