"""Run a bounded local stability check with three clients. No provider calls."""

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg import sql

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from knowflow.db import db
from knowflow.load_check import MIX, percentile
from knowflow.main import app


def client(index):
    browser = TestClient(app, base_url="http://testserver/api/v1/")
    browser.post("auth/login", json={"user_id": "employee"}).raise_for_status()
    return browser


def turn(browser, index):
    q, key = MIX[index % len(MIX)]
    start = time.monotonic()
    sid = browser.post("sessions", json={}).raise_for_status().json()["session_id"]
    tid = (
        browser.post(
            f"sessions/{sid}/messages", json={"question": q, "request_id": str(uuid4())}
        )
        .raise_for_status()
        .json()["turn_id"]
    )
    while time.monotonic() - start < 125:
        row = browser.get("turns/" + tid).raise_for_status().json()
        if row["state"] in ("queued", "running", "reviewing"):
            time.sleep(0.4)
            continue
        if row["state"] != "published" or [x["claim_key"] for x in row["claims"]] != [
            key
        ]:
            raise RuntimeError("Unexpected publication or failure")
        return round((time.monotonic() - start) * 1000)
    raise TimeoutError("No terminal response")


def checkpoint(window, durations):
    with db() as c:
        stats = c.execute("""SELECT count(*) n, count(*) FILTER (WHERE state!='published') unfinished,
                 (SELECT count(*) FROM deepseek_attempts) external_attempts,
                 (SELECT count(*) FROM tool_calls WHERE status='ok') tools,
                 (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()) db_sessions,
                 pg_total_relation_size('turns') turn_bytes
                 FROM turns""").fetchone()
        if stats["external_attempts"] or stats["unfinished"]:
            raise RuntimeError("Unexpected attempts or pending turns")
    print(
        json.dumps(
            dict(
                window=window,
                count=len(durations),
                p95=percentile(durations, 95),
                **stats,
            )
        ),
        flush=True,
    )


def run(minutes):
    # Independent clients, one application lifespan. Each new triplet is submitted
    # after the previous triplet finishes, and at most once per 15 seconds.
    with TestClient(app) as server, ThreadPoolExecutor(max_workers=3) as pool:
        server.get("/api/v1/health").raise_for_status()
        clients = [client(i) for i in range(3)]
        try:
            turn(clients[0], 0)
            start = time.monotonic()
            end = start + minutes * 60
            n = 0
            results = []
            window = 1
            while time.monotonic() < end:
                tick = time.monotonic()
                results.extend(pool.map(turn, clients, range(n, n + 3)))
                n += 3
                time.sleep(max(0, min(end, tick + 15) - time.monotonic()))
                if time.monotonic() >= min(end, start + window * 300):
                    checkpoint(window, results)
                    window += 1
                    results = []
        finally:
            for browser in clients:
                browser.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--minutes", choices=[1, 30], type=int, default=30)
    parser.add_argument("--local-only", action="store_true", required=True)
    args = parser.parse_args()
    name = "test_steady_" + uuid4().hex
    schema = sql.Identifier(name)
    with db() as c:
        if (
            c.info.host not in ("127.0.0.1", "localhost", "::1")
            or c.info.dbname != "knowflow"
        ):
            raise RuntimeError("Only the local KnowFlow test database is supported")
        c.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
    try:
        with TemporaryDirectory(prefix="kf-steady-") as work:
            os.environ.update(
                PGOPTIONS=f"-c search_path={name},public",
                KF_DEEPSEEK_ENABLED="0",
                DEEPSEEK_API_KEY="",
                KF_FILES=work,
                KF_ORT_THREADS="2",
                KF_DEMO="1",
                KF_DRILL="",
                KF_DISPATCH_WORKERS="2",
            )
            with db() as c:
                if c.execute("SELECT current_schema() AS s").fetchone()["s"] != name:
                    raise RuntimeError("Schema isolation failed")
            run(args.minutes)
    finally:
        with db() as c:
            c.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


if __name__ == "__main__":
    main()
