"""Opt-in, disposable local PostgreSQL load exercise. No provider calls."""

import argparse
import json
import os
import platform
import queue
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from math import ceil
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from psycopg import sql
from psycopg.conninfo import make_conninfo

from . import business, chat, deepseek, dispatcher, gateway, knowledge, seed
from .db import db, uid
from .retrieval import embedding_profile, reranker_profile, today

MIX = (
    ("出差需提前多久申请？", "notice"),
    ("我还有几天年假？", "balance"),
    ("VPN 2.1 登录超时", "ticket"),
    ("出差需提前多久申请？", "notice"),
    ("我还有几天年假？", "balance"),
    ("出差需提前多久申请？", "notice"),
    ("VPN 3.0 登录超时", "ticket"),
    ("出差需提前多久申请？", "notice"),
    ("我还有几天年假？", "balance"),
    ("出差需提前多久申请？", "notice"),
)


def emit(**event):
    print(json.dumps(event, ensure_ascii=False), flush=True)


def percentile(values, n):
    return sorted(values)[ceil(len(values) * n / 100) - 1]


@contextmanager
def isolated(fast):
    name = "kf_load_" + uid().replace("-", "")
    with db() as admin, tempfile.TemporaryDirectory(prefix="kf-load-") as work:
        if (
            admin.info.host not in {"localhost", "127.0.0.1", "::1", "db"}
            or admin.info.dbname != "knowflow"
        ):
            raise RuntimeError("Local KnowFlow test server required")
        admin.autocommit = True
        target = sql.Identifier(name)
        config = {
            "DATABASE_URL": make_conninfo(
                os.getenv("DATABASE_URL", ""),
                host=admin.info.host,
                port=admin.info.port,
                user=admin.info.user,
                password=admin.info.password,
                dbname=name,
            ),
            "KF_FILES": work,
            "KF_DEMO": "1",
            "KF_DRILL": "",
            "KF_DEEPSEEK_ENABLED": "0",
            "DEEPSEEK_API_KEY": "",
            "PGOPTIONS": "",
            "KF_ORT_THREADS": "1",
        }
        if fast:
            config["KF_MODELS"] = str(Path(work) / "offline")
        admin.execute(sql.SQL("CREATE DATABASE {}").format(target))
        try:
            with (
                patch.dict(os.environ, config),
                patch.object(
                    deepseek, "_post", side_effect=RuntimeError("Network forbidden")
                ),
            ):
                with db() as c:
                    if c.info.dbname != name:
                        raise RuntimeError("Database isolation failed")
                yield work
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(target))


async def local_invoke(call, name, args):
    # Only one dispatcher runs. Keep receipt, subject, authorization, and tally checks.
    previous = os.environ.get("KF_CALL_ID")
    os.environ["KF_CALL_ID"] = call
    try:
        return business.run(name, args)
    finally:
        if previous is None:
            del os.environ["KF_CALL_ID"]
        else:
            os.environ["KF_CALL_ID"] = previous


def read_one(conn, query, *args):
    return conn.execute(query, args).fetchone()


def probe(conn, work):
    if shutil.disk_usage(work).free < 512 * 1024 * 1024:
        raise RuntimeError("Free space below 512 MiB")
    data = read_one(
        conn,
        """SELECT
      (SELECT count(*) FROM turns WHERE state IN ('running','queued','reviewing')) backlog,
      (SELECT count(*) FROM ingest_jobs WHERE status IN ('queued','processing')) pending,
      (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()) connections,
      pg_database_size(current_database()) db_bytes""",
    )
    peak = Path("/sys/fs/cgroup/memory.peak")
    if peak.is_file():
        data["container_peak_bytes"] = int(peak.read_text().strip())
    return data


def intake(batch, stage):
    with db() as c:
        c.autocommit = True
        ids = []
        for kb, name, data in batch:
            with c.transaction():
                job = knowledge._enqueue(
                    c,
                    "maintainer",
                    kb,
                    f"阶段{stage}-{name}",
                    data,
                    "负载",
                    today(),
                    None,
                )
                ids.append(job["job_id"])
        for job_id in ids:
            knowledge.process_one(c, job_id)
        if read_one(
            c,
            "SELECT count(*) n FROM ingest_jobs WHERE job_id=ANY(%s) AND status='ready_for_publish'",
            ids,
        )["n"] != len(ids):
            raise RuntimeError("Background ingestion failed")
    return len(ids)


def enqueue(sid, index):
    question, key = MIX[index % len(MIX)]
    started = time.monotonic()
    tid = chat.send(
        sid, chat.Question(question=question, request_id=uid()), user="employee"
    )["turn_id"]
    return tid, key, started


def _role_timings(conn, ids):
    rows = conn.execute(
        """SELECT stage,count(*) n,percentile_disc(0.95)
               WITHIN GROUP (ORDER BY spans.duration_ms) p95
           FROM spans JOIN traces USING(trace_id)
           WHERE turn_id=ANY(%s) GROUP BY stage""",
        (ids,),
    )
    return {r["stage"]: r["p95"] for r in rows}


def stage(conn, work, count, width, number, batch=()):
    before = probe(conn, work)
    ids = []
    durations = []
    waits = []
    tools = 0
    ready = queue.Queue()
    events = [threading.Event() for _ in range(width)]
    quit_event = threading.Event()
    start = time.monotonic()

    def submit(slot):
        try:
            for i in range(slot, count, width):
                if quit_event.is_set():
                    return
                sid = chat.start(user="employee")["session_id"]
                ready.put((slot, *enqueue(sid, i)))
                if not events[slot].wait(125):
                    raise TimeoutError("No terminal response")
                events[slot].clear()
        except Exception as exc:  # noqa: BLE001 - main thread re-raises worker failure
            ready.put(exc)

    with ThreadPoolExecutor(max_workers=width + 1) as pool:
        senders = [pool.submit(submit, i) for i in range(width)]
        background = pool.submit(intake, batch, number) if batch else None
        pending = {}
        try:
            while len(durations) < count:
                if not pending or not ready.empty():
                    message = ready.get(timeout=125)
                    if isinstance(message, Exception):
                        raise message
                    slot, tid, key, t0 = message
                    pending[tid] = (slot, key, t0)
                turn = dispatcher.take()
                if not turn:
                    raise RuntimeError("Lost turn")
                tid = turn["turn_id"]
                while tid not in pending:
                    message = ready.get(timeout=125)
                    if isinstance(message, Exception):
                        raise message
                    slot, queued, key, t0 = message
                    pending[queued] = (slot, key, t0)
                slot, key, t0 = pending.pop(tid)
                waits.append(round((time.monotonic() - t0) * 1000))
                dispatcher.dispatch(turn)
                result = chat.turn(tid, user="employee")
                elapsed = round((time.monotonic() - t0) * 1000)
                verification = read_one(
                    conn,
                    """SELECT
                    (SELECT count(*) FROM tool_calls WHERE turn_id=%s) tools,
                    (SELECT count(*) FROM publications JOIN reviews USING(review_id)
                    WHERE publications.turn_id=%s AND reviews.status='approved') approved""",
                    tid,
                    tid,
                )
                if (
                    result["state"] != "published"
                    or [r["claim_key"] for r in result["claims"]] != [key]
                    or verification["tools"] != int(key == "balance")
                    or verification["approved"] != 1
                    or elapsed > 120000
                ):
                    raise RuntimeError("Incorrect, expired or unreviewed turn")
                durations.append(elapsed)
                ids.append(tid)
                tools += verification["tools"]
                events[slot].set()
                if len(durations) % 25 == 0:
                    probe(conn, work)
            seconds = time.monotonic() - start
            for sender in senders:
                sender.result()
            ingested = background.result() if background else 0
        finally:
            quit_event.set()
            for event in events:
                event.set()
    emit(
        stage=number,
        width=width,
        completed=len(durations),
        tools=tools,
        p50=percentile(durations, 50),
        p95=percentile(durations, 95),
        submit_to_dispatch_p95=percentile(waits, 95),
        seconds=round(seconds, 3),
        goodput=round(count / seconds, 3),
        ingested=ingested,
        role_p95=_role_timings(conn, ids),
        before=before,
        after=probe(conn, work),
    )


def recovery(conn):
    sid = chat.start(user="employee")["session_id"]
    tid, *_ = enqueue(sid, 0)
    chat.cancel(
        tid, chat.Cancel(request_id=uid(), expected_revision=1), user="employee"
    )
    if chat.turn(tid, user="employee")["state"] != "cancelled" or dispatcher.take():
        raise RuntimeError("Cancellation failed")
    try:
        chat.turn(tid, user="restricted")
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
    else:
        raise RuntimeError("Wrong owner")
    rejected = chat.send(
        sid,
        chat.Question(question="查询同事年假余额", request_id=uid()),
        user="employee",
    )["turn_id"]
    dispatcher.dispatch(dispatcher.take())
    if (
        chat.turn(rejected, user="employee")["state"] != "sources_only"
        or read_one(
            conn, "SELECT count(*) n FROM tool_calls WHERE turn_id=%s", rejected
        )["n"]
    ):
        raise RuntimeError("Refusal failed")
    if read_one(conn, "SELECT count(*) n FROM deepseek_attempts")["n"]:
        raise RuntimeError("Unexpected provider attempt")
    active = read_one(conn, "SELECT count(*) n FROM version_releases")["n"]
    status = read_one(
        conn,
        """SELECT count(*) n FROM turns WHERE state IN ('running','queued','reviewing')""",
    )
    if status["n"] or active != len(list(seed.samples())):
        raise RuntimeError("Unexpected publication or unfinished turn")
    emit(recovery="cancel, owner, deny, no provider attempts", active=active)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Offline hashing, no reranker, direct business handler",
    )
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="One ten-request stage per condition; not a full run",
    )
    parser.add_argument("--local-disposable-db", action="store_true", required=True)
    args = parser.parse_args()
    with (
        isolated(args.fast) as work,
        patch.object(
            gateway, "_invoke", local_invoke if args.fast else gateway._invoke
        ),
    ):
        start = time.monotonic()
        seed.initialize()
        batch = list(seed.samples())[:4]
        with db() as conn:
            conn.autocommit = True
            emit(
                system=platform.system(),
                python=platform.python_version(),
                cores=os.cpu_count(),
                embedding=embedding_profile(),
                rerank=reranker_profile(),
                fast=args.fast,
                init_seconds=round(time.monotonic() - start, 3),
            )
            stage(conn, work, 10, 1, "warm")
            for label, files in (("base", ()), ("ingest", batch)):
                widths = (1,) if args.smoke else (1, 3, 6, 3, 1)
                for i, width in enumerate(widths, 1):
                    stage(
                        conn,
                        work,
                        10 if args.smoke else 100,
                        width,
                        label + str(i),
                        files,
                    )
            recovery(conn)
    emit(cleanup="done")


if __name__ == "__main__":
    main()
