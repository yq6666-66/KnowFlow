"""Run local HTTP comparisons against fresh, disposable KnowFlow databases."""

import argparse
import hashlib
import os
import platform
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from knowflow import knowledge, retrieval, seed
from knowflow.db import db, uid
from knowflow.load_check import MIX, _role_timings, emit, isolated, percentile, probe
from knowflow.main import app

# In the disposable database only, observe actual queue transitions. Both times
# are from PostgreSQL's own clock, not differences of independent percentiles.
TIMING = """
CREATE TABLE bench_queue(turn_id text PRIMARY KEY, queued timestamptz, taken timestamptz,finished timestamptz);
CREATE FUNCTION bench_stamp() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='INSERT' THEN
   INSERT INTO bench_queue(turn_id,queued) VALUES(NEW.turn_id,clock_timestamp());
 ELSIF OLD.state='queued' AND NEW.state='running' THEN
   UPDATE bench_queue SET taken=clock_timestamp() WHERE turn_id=NEW.turn_id;
 ELSIF NEW.state='published' THEN
   UPDATE bench_queue SET finished=clock_timestamp() WHERE turn_id=NEW.turn_id;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER bench_observer AFTER INSERT OR UPDATE OF state ON turns
 FOR EACH ROW EXECUTE FUNCTION bench_stamp();
"""

VERIFY = """
SELECT q.turn_id, round(extract(epoch FROM (q.taken-q.queued))*1000)::int wait_ms,
 round(extract(epoch FROM (q.finished-q.taken))*1000)::int execution_ms,
 t.state, tr.duration_ms, tr.trace_id,
 (SELECT count(*) FROM tool_calls z WHERE z.turn_id=q.turn_id) tool_count,
 (SELECT count(*) FROM tool_calls z WHERE z.turn_id=q.turn_id AND z.status='ok') successful,
 (SELECT count(*) FROM publications p JOIN reviews r USING(review_id)
  WHERE p.turn_id=q.turn_id AND r.status='approved') approved
 FROM bench_queue q JOIN turns t USING(turn_id) JOIN traces tr USING(turn_id)
 WHERE q.turn_id=ANY(%s)
"""


def fingerprint():
    h = hashlib.sha256()
    for f in [
        Path(__file__).resolve(),
        *sorted((ROOT / "backend/knowflow").rglob("*")),
    ]:
        if f.suffix in (".py", ".sql"):
            h.update(f.relative_to(ROOT).as_posix().encode())
            h.update(f.read_bytes())
    return h.hexdigest()


def resident():
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("faults", wintypes.DWORD),
                ("peak", ctypes.c_size_t),
                ("rss", ctypes.c_size_t),
                ("more", ctypes.c_size_t * 6),
            ]

        info = Counters()
        info.cb = ctypes.sizeof(info)
        proc = ctypes.windll.kernel32.GetCurrentProcess
        proc.restype = wintypes.HANDLE
        ok = ctypes.windll.psapi.GetProcessMemoryInfo(
            wintypes.HANDLE(proc()), ctypes.byref(info), info.cb
        )
        if not ok:
            raise ctypes.WinError()
        return info.rss
    if sys.platform == "linux":
        return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf(
            "SC_PAGE_SIZE"
        )
    return None


@contextmanager
def serve():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        config = uvicorn.Config(
            app, log_level="warning", access_log=False, lifespan="on"
        )
        server = uvicorn.Server(config)
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            timeout = time.monotonic() + 240
            while not server.started:
                if not thread.is_alive() or time.monotonic() > timeout:
                    raise RuntimeError("Local API startup failed")
                time.sleep(0.1)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}/api/v1/"
        finally:
            server.should_exit = True
            thread.join(90)
            if thread.is_alive():
                raise RuntimeError("API shutdown timed out")


def client(stack, url, user):
    browser = stack.enter_context(
        httpx.Client(base_url=url, trust_env=False, timeout=35)
    )
    browser.post("auth/login", json={"user_id": user}).raise_for_status()
    return browser


def send(browser, question):
    sid = browser.post("sessions", json={}).raise_for_status().json()["session_id"]
    return (
        browser.post(
            f"sessions/{sid}/messages",
            json={"question": question, "request_id": uid()},
        )
        .raise_for_status()
        .json()["turn_id"]
    )


def poll(browser, tid, started):
    while time.monotonic() - started < 125:
        row = browser.get("turns/" + tid).raise_for_status().json()
        if row["state"] not in ("queued", "running", "reviewing"):
            return row
        time.sleep(0.25)
    raise TimeoutError(tid)


def request(browser, index):
    question, key = MIX[index % len(MIX)]
    started = time.monotonic()
    tid = send(browser, question)
    answer = poll(browser, tid, started)
    elapsed = round((time.monotonic() - started) * 1000)
    expected = {
        "notice": "2 个工作日",
        "balance": "余额为 3 天",
        "ticket": "2.1 登录超时，检查代理设置"
        if "2.1" in question
        else "3.0 登录超时，校准系统时间",
    }
    if (
        answer["state"] != "published"
        or [item["claim_key"] for item in answer["claims"]] != [key]
        or expected[key] not in answer["claims"][0]["text"]
        or not answer["claims"][0]["citation_ids"]
        or elapsed > 120000
    ):
        emit(failed_turn=tid, state=answer["state"], elapsed_ms=elapsed)
        raise RuntimeError("Unexpected outcome, aborted")
    return {"turn_id": tid, "index": index, "elapsed_ms": elapsed, "key": key}


def ingest(browser, docs, label):
    with db() as c:
        c.autocommit = True
        ids = []
        for kb, name, data in docs:
            r = browser.post(
                f"knowledge-bases/{kb}/documents",
                files={"file": (label + "-" + name, data)},
                data={"request_id": uid()},
            )
            ids.append(r.raise_for_status().json()["job_id"])
        for jid in ids:
            if not knowledge.process_one(c, jid):
                raise RuntimeError("Ingestion was not claimed")
        n = c.execute(
            "SELECT count(*) n FROM ingest_jobs WHERE job_id=ANY(%s) AND status='ready_for_publish'",
            (ids,),
        ).fetchone()["n"]
        if n != len(ids):
            raise RuntimeError("Ingestion failed")
    return n


def resources(c, work):
    return dict(
        **probe(c, work),
        rss_bytes=resident(),
        queued=c.execute(
            "SELECT count(*) AS n FROM turns WHERE state='queued'"
        ).fetchone()["n"],
    )


def summarize(
    conn, rows, label, width, start, samples, ingested, foreground, cpu, inference
):
    ids = [r["turn_id"] for r in rows]
    records = {r["turn_id"]: r for r in conn.execute(VERIFY, (ids,)).fetchall()}
    if len(records) != len(rows):
        raise RuntimeError("Trace count mismatch")
    for r in rows:
        data = records[r["turn_id"]]
        if not (
            data["state"] == "published"
            and data["approved"] == 1
            and data["tool_count"] == data["successful"] == int(r["key"] == "balance")
            and data["wait_ms"] is not None
            and data["execution_ms"] is not None
            and data["duration_ms"] is not None
        ):
            raise RuntimeError(
                "Missing trace, approval or tool receipt: " + r["turn_id"]
            )
        r.update(data)
    if (
        samples[-1]["backlog"]
        or samples[-1]["pending"]
        or conn.execute("SELECT 1 FROM deepseek_attempts LIMIT 1").fetchone()
    ):
        raise RuntimeError("Backlog, pending import or unexpected external attempt")
    vals = [r["elapsed_ms"] for r in rows]
    if inference["error"] or not inference["e5"] or not inference["bge"]:
        raise RuntimeError("Missing local inference or fallback instead of real models")
    emit(
        stage=label,
        width=width,
        count=len(rows),
        seconds=round(foreground, 3),
        drain_s=round(time.monotonic() - start - foreground, 3),
        goodput=round(len(rows) / foreground, 3),
        p50=percentile(vals, 50),
        p95=percentile(vals, 95),
        first_ms=vals[0],
        local_inference={k: len(v) for k, v in inference.items()},
        inference_p95={k: percentile(inference[k], 95) for k in ("e5", "bge")},
        queue_p95=percentile([r["wait_ms"] for r in rows], 95),
        execution_p95=percentile([r["execution_ms"] for r in rows], 95),
        trace_p95=percentile([r["duration_ms"] for r in rows], 95),
        role_p95=_role_timings(conn, ids),
        tools=sum(r["tool_count"] for r in rows),
        ingested=ingested,
        before=samples[0],
        after=samples[-1],
        cpu_s=round(time.process_time() - cpu, 3),
        sampled_max={
            k: max(s[k] for s in samples if s[k] is not None)
            for k in ("connections", "queued", "backlog", "pending", "rss_bytes")
            if samples[0][k] is not None
        },
        samples=len(samples),
        attempts=rows,
    )


def stage(
    conn,
    work,
    clients,
    maintainer,
    inference,
    label,
    width,
    count,
    docs=(),
    steady_seconds=0,
):
    for values in inference.values():
        values.clear()
    samples = [resources(conn, work)]
    start = time.monotonic()
    cpu = time.process_time()
    rows = []
    emit(start_stage=label, width=width, stamp=time.time())

    stop = Event()

    def drive(slot):
        records = []
        try:
            for i in range(slot, count, width):
                if stop.is_set():
                    break
                records.append(request(clients[slot], i))
            return records
        except Exception:
            stop.set()
            raise

    with ThreadPoolExecutor(max_workers=width + 1) as pool:
        job = pool.submit(ingest, maintainer, docs, label) if docs else None
        if steady_seconds:
            while time.monotonic() < start + steady_seconds:
                tick = time.monotonic()
                rows.extend(
                    pool.map(
                        request, clients[:width], range(len(rows), len(rows) + width)
                    )
                )
                samples.append(resources(conn, work))
                time.sleep(
                    max(0, min(start + steady_seconds, tick + 15) - time.monotonic())
                )
        else:
            workers = [pool.submit(drive, i) for i in range(width)]
            try:
                while not all(f.done() for f in workers):
                    for f in workers:
                        if f.done():
                            f.result()
                    if job and job.done():
                        job.result()
                    samples.append(resources(conn, work))
                    wait(workers, timeout=0.4)
            finally:
                stop.set()
            for f in workers:
                rows.extend(f.result())
            rows.sort(key=lambda r: r["index"])
        foreground = time.monotonic() - start
        ingested = job.result() if job else 0
    samples.append(resources(conn, work))
    summarize(
        conn, rows, label, width, start, samples, ingested, foreground, cpu, inference
    )


def recovery(conn, employee, restricted, publications):
    tid = send(employee, MIX[1][0])
    employee.post(
        f"turns/{tid}/cancel", json={"expected_revision": 1, "request_id": uid()}
    ).raise_for_status()
    if restricted.get("turns/" + tid).status_code != 404:
        raise RuntimeError("Cross-account read was not denied")
    start = time.monotonic()
    rejected = send(employee, "查询同事年假余额")
    if poll(employee, rejected, start)["state"] != "sources_only":
        raise RuntimeError("Refusal expected")
    verified = request(employee, 0)
    if (
        employee.get("turns/" + tid).raise_for_status().json()["state"] != "cancelled"
        or conn.execute(
            "SELECT 1 FROM publications WHERE turn_id=ANY(%s)", ([tid, rejected],)
        ).fetchone()
        or conn.execute(
            "SELECT 1 FROM tool_calls WHERE turn_id=%s", (rejected,)
        ).fetchone()
        or conn.execute("SELECT 1 FROM deepseek_attempts").fetchone()
        or conn.execute("SELECT * FROM version_releases ORDER BY version_id").fetchall()
        != publications
        or conn.execute(
            "SELECT 1 FROM turns WHERE state IN ('running','reviewing','queued')"
        ).fetchone()
    ):
        raise RuntimeError("Unexpected recovery outcome")
    emit(
        recovery="passed",
        refusal_and_next_answer_ms=round((time.monotonic() - start) * 1000),
        cancelled=tid,
        rejected=rejected,
        restored=verified["turn_id"],
        active=len(publications),
    )


def measure(args):
    with db() as local:
        if (
            local.info.host not in ("localhost", "::1", "127.0.0.1")
            or local.info.dbname != "knowflow"
        ):
            raise RuntimeError("Local KnowFlow database only")
    signature = fingerprint()
    os.environ["KF_DISPATCH_WORKERS"] = str(args.workers)
    with isolated(False) as work, ExitStack() as stack:
        conn = stack.enter_context(db())
        conn.autocommit = True
        if not conn.info.dbname.startswith("kf_load_"):
            raise RuntimeError("Private database required")
        os.environ["KF_ORT_THREADS"] = str(args.ort)
        started = time.monotonic()
        url = stack.enter_context(serve())
        clients = [client(stack, url, "employee") for _ in range(6)]
        maintainer = client(stack, url, "maintainer")
        restricted = client(stack, url, "restricted")
        models = clients[0].get("health").raise_for_status().json()["models"]
        if not (
            models["embedding"].startswith("multilingual-e5-small/onnx/")
            and models["rerank"].startswith("bge-reranker-base/onnx/")
        ):
            raise RuntimeError("Real local models required")
        if clients[0].get("generation/status").raise_for_status().json()["enabled"]:
            raise RuntimeError("External generation enabled")
        emit(
            system=platform.system(),
            python=platform.python_version(),
            cores=os.cpu_count(),
            workers=args.workers,
            reuse=os.getenv("KF_MCP_REUSE", "1") == "1",
            ort=args.ort,
            models=models,
            source=signature,
            smoke=args.smoke,
            steady=args.steady,
            init_s=round(time.monotonic() - started, 3),
        )
        conn.execute(TIMING)
        original = conn.execute(
            "SELECT * FROM version_releases ORDER BY version_id"
        ).fetchall()
        docs = list(seed.samples())[:4]

        # The wrapper measures the real ONNX call (including its lock wait).
        # Unexpected failures count even if the caller returns a degraded ranking.
        native = retrieval._run
        inference = {"e5": [], "bge": [], "error": []}

        def instrument(kind, profile, texts):
            tick = time.monotonic()
            try:
                result = native(kind, profile, texts)
            except Exception:
                inference["error"].append(kind)
                raise
            inference[kind].append(round((time.monotonic() - tick) * 1000))
            return result

        stack.enter_context(patch.object(retrieval, "_run", instrument))

        def run(*a, **kw):
            stage(conn, work, clients, maintainer, inference, *a, **kw)

        run("warmup", 1, 10)
        if args.steady:
            for i in range(6):
                run(f"steady{i + 1}", 3, 0, steady_seconds=300)
        else:
            for prefix, batch in (("base", ()), ("ingest", docs)):
                for i, width in enumerate((3,) if args.smoke else (1, 3, 6, 3, 1)):
                    run(f"{prefix}{i + 1}", width, 10 if args.smoke else 100, batch)
        recovery(conn, clients[0], restricted, original)
        current = fingerprint()
        emit(same_source=current == signature, final_source=current)
        if current != signature and not args.smoke:
            raise RuntimeError("Source changed during the run")
    emit(cleanup="complete")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-only", action="store_true", required=True)
    parser.add_argument("--workers", type=int, choices=(1, 2), required=True)
    parser.add_argument("--ort", type=int, choices=(1, 2, 3, 4), default=2)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--smoke", action="store_true")
    group.add_argument("--steady", action="store_true")
    opts = parser.parse_args()
    os.chdir(ROOT / "backend")
    measure(opts)
