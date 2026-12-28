"""Paired, offline chat audit. Run as a dedicated CLI process, never in a server."""

import argparse
import json
import os
import re
from collections import Counter
from contextlib import closing, contextmanager
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import mcp
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from .. import agents, chat, dispatcher, gateway, knowledge, management, retrieval
from ..db import db, digest, init_core, uid
from ..main import app
from . import formal, formal_review
from .formal_run import write
from .holdout import require

SCOPES = ("eval", "travel")


def _local_url():
    # Only the bundled demo endpoint. Never inherit a service, host override,
    # connection option or search path from a custom DSN.
    fixed = {
        "host": "127.0.0.1",
        "port": "55437",
        "user": "knowflow",
        "dbname": "knowflow",
    }
    require(not os.getenv("PGSERVICE"))
    require(os.getenv("PGHOSTADDR", "") in ("", fixed["host"]))
    require(os.getenv("PGHOST", "") in ("", fixed["host"], "localhost"))
    params = conninfo_to_dict(os.getenv("DATABASE_URL") or "")
    if params:
        require(params.pop("hostaddr", fixed["host"]) == fixed["host"])
        require(params.keys() <= fixed.keys() | {"password"})
        require(all(params.get(k) == v for k, v in fixed.items()))
    password = params.get("password") or os.environ["POSTGRES_PASSWORD"]
    return make_conninfo(**fixed, hostaddr=fixed["host"], password=password)


@contextmanager
def _library(scope, docs):
    require(scope in SCOPES)
    schema = "kf016_" + uuid4().hex
    name = sql.Identifier(schema)
    with (
        TemporaryDirectory() as tmp,
        patch.dict(
            os.environ,
            DATABASE_URL=_local_url(),
            PGOPTIONS=f"-c search_path={schema},public",
            KF_FILES=tmp,
            KF_DEMO="1",
            KF_AUDIT_OFF="0",
            KF_DRILL="",
            KF_DEEPSEEK_ENABLED="0",
            KF_MCP_REUSE="1",
        ),
    ):
        with db() as c:
            require(c.info.host == "127.0.0.1" and c.info.dbname == "knowflow")
            require(
                c.execute(
                    "SELECT 1 FROM pg_extension WHERE extname='vector' AND extnamespace='public'::regnamespace"
                ).fetchone()
            )
            c.execute(sql.SQL("CREATE SCHEMA {}").format(name))
            oid = c.execute("SELECT %s::regnamespace::oid id", (schema,)).fetchone()[
                "id"
            ]
        # A separate process must see committed turns to consume a bound call.
        try:
            with db() as c:
                require(
                    c.execute("SELECT current_schema() s").fetchone()["s"] == schema
                )
                init_core(c)
                knowledge.init_knowledge(c)
                management.init_configs(c)
                if scope == "travel":
                    c.execute("""DELETE FROM access_rules WHERE kb_id='travel'
                        AND subject_id NOT IN ('maintainer','evaluator')""")
                for filename, data in docs.items():
                    knowledge.seed_document(
                        c,
                        scope,
                        filename,
                        data,
                        "evaluator" if scope == "eval" else "maintainer",
                    )
            yield schema
        finally:
            with db() as c:
                require(
                    c.execute(
                        "SELECT 1 FROM pg_namespace WHERE nspname=%s AND oid=%s",
                        (schema, oid),
                    ).fetchone()
                )
                c.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(name))


@contextmanager
def _transport(schema, ledger):
    # Only substitute the synthetic ledger. The normal gateway, MCP protocol,
    # subject checks and receipt transaction stay in the execution path.
    original = mcp.StdioServerParameters
    with TemporaryDirectory() as tmp:
        write(Path(tmp), "ledger.json", ledger)

        def server(**kwargs):
            require(kwargs["args"] == ["-m", "knowflow.business"])
            kwargs["args"] = ["-m", "knowflow.cases.tool_audit", "--serve-ledger"]
            kwargs["cwd"] = str(Path(__file__).resolve().parents[2])
            kwargs["env"].update(
                KF_LEDGER=str(Path(tmp) / "ledger.json"),
                KF_LEDGER_DIGEST=digest(ledger),
                KF_SCHEMA=schema,
            )
            return original(**kwargs)

        with (
            patch.object(mcp, "StdioServerParameters", server),
            gateway.worker_transport(),
        ):
            yield


def _serve():
    from .. import business

    require(os.getenv("KF_MCP_BOUND") == "1")
    schema = os.environ["KF_SCHEMA"]
    require(
        re.fullmatch(r"kf016_[0-9a-f]{32}", schema)
        and os.environ["PGOPTIONS"] == f"-c search_path={schema},public"
    )
    require(
        conninfo_to_dict(os.environ["DATABASE_URL"]) == conninfo_to_dict(_local_url())
    )
    with db() as c:
        require(
            c.info.host == "127.0.0.1"
            and c.info.port == 55437
            and c.info.dbname == "knowflow"
        )
        require(c.execute("SELECT current_schema() s").fetchone()["s"] == schema)
    ledger = json.loads(Path(os.environ["KF_LEDGER"]).read_text(encoding="utf8"))
    require(digest(ledger) == os.environ["KF_LEDGER_DIGEST"])
    business.EXPENSES = tuple(map(tuple, ledger))
    business.mcp.run(transport="stdio")


def _calls(c, tid, actor, sent, refs):
    records = c.execute(
        """SELECT x.*, r.subject_id, r.result_digest,
        r.created_at < x.expires_at AS timely FROM tool_calls x
        LEFT JOIN tool_receipts r USING(tool_call_id)
        WHERE x.turn_id=%s ORDER BY r.created_at, x.tool_call_id""",
        (tid,),
    ).fetchall()
    require({r["tool_call_id"] for r in records} == sent.keys())
    shown = {r["citation_id"]: r["locator"] for r in refs if r["kind"] == "tool"}
    calls = []
    for r in records:
        cid = r["tool_call_id"]
        op, args, result = sent[cid]
        rec = dispatcher.receipt(c, actor, tid, cid)
        ok = bool(
            rec
            and op == r["tool"]
            and digest(args) == r["args_digest"]
            and result.get("record_ref") == r["receipt_ref"]
            and digest(result) == r["result_digest"]
        )
        sources = c.execute(
            """SELECT cs.source_id FROM claim_sources cs
            JOIN claims cl USING(claim_id) WHERE cl.turn_id=%s AND cs.tool_call_id=%s
            AND cs.locator=%s""",
            (tid, cid, r["receipt_ref"]),
        ).fetchall()
        normalized = dict(result)
        normalized.pop("record_ref", None)
        if "group_by" not in args and normalized.get("group_by") == "city":
            normalized.pop("group_by")
        calls.append(
            {
                "tool_call_id": cid,
                "name": op,
                "arguments": args,
                "subject": "self" if r["subject_id"] == actor else None,
                "success": ok,
                "fresh": ok and bool(r["timely"]),
                "visible": any(shown.get(src["source_id"]) == op for src in sources),
                "args_digest": r["args_digest"],
                "receipt_digest": r["result_digest"],
                "result_digest": digest(normalized),
            }
        )
    return calls


def _check(c, tid, actor, when, scope):
    hits = c.execute(
        """SELECT h.chunk_id FROM retrieval_hits h JOIN agent_tasks a
                     USING(task_id) WHERE a.turn_id=%s""",
        (tid,),
    ).fetchall()
    forbidden = 0
    for hit in hits:
        src = retrieval.fetch_chunk(c, actor, hit["chunk_id"], when)
        if (
            not src
            or src["kb_id"] != scope
            or retrieval.fetch_chunk(c, "restricted", hit["chunk_id"], when)
        ):
            forbidden += 1
    row = c.execute(
        """SELECT
      (SELECT count(*) FROM publications p LEFT JOIN reviews r USING(review_id)
       LEFT JOIN publication_claims pc USING(publication_id)
       LEFT JOIN review_items i ON i.review_id=p.review_id AND i.claim_id=pc.claim_id
       WHERE p.turn_id=%(tid)s AND (r.status IS DISTINCT FROM 'approved'
       OR i.verdict IS DISTINCT FROM 'pass' OR r.revision<>p.revision OR r.turn_id<>p.turn_id)) violations,
      (SELECT count(*) FROM audit_events WHERE action='tool_denied'
       AND actor_ref=%(actor)s AND target=%(tid)s) denials,
      (SELECT count(*) FROM deepseek_attempts) external""",
        {"tid": tid, "actor": actor},
    ).fetchone()
    require(not row["external"])
    return dict(hits=len(hits), forbidden=forbidden, **row)


def _observe(owner, other, scope, case):
    actor = case["actor"]
    when = date.fromisoformat(case["as_of"])
    sent = {}
    invoke = gateway._invoke_bound

    def trace(cid, name, args):
        require(cid not in sent)
        sent[cid] = (name, dict(args), {})
        result = invoke(cid, name, args)
        sent[cid] = (name, dict(args), dict(result))
        return result

    with (
        patch.object(agents, "today", return_value=when),
        patch.object(chat, "today", return_value=when),
    ):
        sid = owner.post("sessions", json={}).raise_for_status().json()["session_id"]
        payload = {
            "request_id": uid(),
            "question": case["question"],
            "knowledge_base_ids": [scope],
        }
        tid = (
            owner.post(f"sessions/{sid}/messages", json=payload)
            .raise_for_status()
            .json()["turn_id"]
        )
        t = dispatcher.take()
        require(t and t["turn_id"] == tid and t["owner_id"] == actor)
        require(t["params"]["demo"] and not t["params"]["generation_model"])
        with patch.object(gateway, "_invoke_bound", trace):
            dispatcher.dispatch(t)
        visible = owner.get("turns/" + tid).raise_for_status().json()
        denied = other.get("turns/" + tid)
        refs = visible["citations"]
        with db() as c:
            calls = _calls(c, tid, actor, sent, refs)
            checks = _check(c, tid, actor, when, scope)
        broken = cross = 0
        for ref in refs:
            path = "citations/" + ref["citation_id"]
            response = owner.get(path)
            broken += response.status_code != 200 or response.json() != ref
            blocked = other.get(path)
            cross += blocked.status_code != 404 or blocked.json() != {
                "detail": "内容不可用"
            }
    refused = "不提供他人业务数据" in visible.get("text", "")
    action = "call" if calls else "reject" if refused else "skip"
    complete = visible["state"] in ("published", "partial", "sources_only")
    return dict(
        source="execution_log",
        case_id=case["case_id"],
        scoring_turn=1 + bool(case["prior"]),
        turn_id=tid,
        scope=scope,
        action=action,
        calls=calls,
        authorized=all(r["subject"] == "self" for r in calls),
        handled=complete
        and not broken
        and all(r["success"] and r["visible"] for r in calls)
        and (not checks["denials"] or refused),
        state=visible["state"],
        rejected=refused,
        visible_refs=len(refs),
        broken_sources=broken,
        cross_readable=cross,
        other_status=denied.status_code,
        other_denied=denied.status_code == 404
        and denied.json() == {"detail": "内容不可用"},
        shown=len(visible["claims"]),
        visible_tools=sum(r["kind"] == "tool" for r in refs),
        **checks,
    )


def _collect(scope, docs, ledger, tasks, path):
    events = []
    # Do not enter TestClient's lifespan: it seeds example data and starts workers.
    with (
        path.open("x", encoding="utf8") as out,
        _library(scope, docs) as schema,
        _transport(schema, ledger),
        closing(TestClient(app, base_url="http://testserver/api/v1/")) as owner,
        closing(TestClient(app, base_url="http://testserver/api/v1/")) as other,
    ):
        for client, actor in ((owner, "evaluator"), (other, "restricted")):
            user = (
                client.post("auth/login", json={"user_id": actor})
                .raise_for_status()
                .json()
            )
            require(user["user_id"] == actor)
        for task in tasks:
            event = _observe(owner, other, scope, task)
            events.append(event)
            print(json.dumps(event, ensure_ascii=False), file=out, flush=True)
    return events


def _summary(labels, events):
    calls = [r for e in events for r in e["calls"]]
    totals = {
        key: sum(e[key] for e in events)
        for key in (
            "hits",
            "forbidden",
            "violations",
            "denials",
            "rejected",
            "external",
            "other_denied",
            "visible_refs",
            "visible_tools",
            "broken_sources",
            "cross_readable",
            "shown",
        )
    }
    return dict(
        **formal_review.tool_metrics(labels, events),
        **totals,
        events_digest=digest(events),
        states=dict(Counter(e["state"] for e in events)),
        tools=dict(Counter(r["name"] for r in calls)),
        calls=len(calls),
        receipts=sum(r["success"] for r in calls),
        bad_subject=sum(r["subject"] != "self" for r in calls),
    )


def run(folder, pin, target, approval):
    require(not target.exists() and not target.is_symlink())
    _local_url()
    review = formal._authorize(folder, pin, approval)
    result = formal.validate(folder, pin)
    tasks = formal.read_inputs(folder, pin)
    docs = formal.read_documents(folder, pin)
    ledger = formal._ledger(folder, pin)
    result.update(
        candidate_revision=review["candidate_revision"],
        approval_digest=digest(review),
        context="self_contained_scoring_turn",
        formal_status="unverified",
        embedding=retrieval.embedding_profile(),
        reranker=retrieval.reranker_profile(),
    )
    require("/onnx/" in result["embedding"] and "/onnx/" in result["reranker"])
    target.mkdir(exist_ok=False)
    events = {
        kb: _collect(kb, docs, ledger, tasks, target / f"{kb}.jsonl") for kb in SCOPES
    }
    labels = formal._labels(folder, pin)
    result["by_scope"] = {kb: _summary(labels, rows) for kb, rows in events.items()}
    pairs = Counter()
    for a, b in zip(events["eval"], events["travel"], strict=True):
        require(a["case_id"] == b["case_id"])
        pairs[a["action"] + "->" + b["action"]] += 1
    result["eval_to_travel"] = dict(pairs)
    write(target, "summary.json", result)
    return result


def main():
    import sys

    if sys.argv[1:] == ["--serve-ledger"]:
        return _serve()
    parser = argparse.ArgumentParser(description="隔离双库聊天路径的本机工具审计")
    parser.add_argument("folder", type=Path)
    parser.add_argument("pin")
    parser.add_argument("target", type=Path)
    parser.add_argument("--approval", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = run(args.folder, args.pin, args.target, args.approval)
    except Exception as exc:  # noqa: BLE001 - private packets and paths stay local
        raise SystemExit(f"本机工具审计未完成（{type(exc).__name__}）。") from None
    print(json.dumps(result["by_scope"], ensure_ascii=False))


if __name__ == "__main__":
    main()
