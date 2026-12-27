"""Check source, stage, case, recovery and raw latency invariants across local runs."""

import argparse
import csv
import hashlib
import json
from math import ceil
from pathlib import Path


def require(value, label):
    if not value:
        raise ValueError(label)


def read_run(path, workers, steady):
    rows = [
        json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines()
    ]
    header = rows[0]
    require(
        header["workers"] == workers
        and header["steady"] is steady
        and not header["smoke"],
        "mode",
    )
    require(
        rows[-3]["recovery"] == "passed" and rows[-1]["cleanup"] == "complete",
        "recovery",
    )
    require(
        rows[-2]["same_source"] and rows[-2]["final_source"] == header["source"],
        "source changed",
    )
    plan = [("warmup", 1)]
    if steady:
        plan += [(f"steady{i}", 3) for i in range(1, 7)]
    else:
        plan += [
            (f"{mode}{i}", width)
            for mode in ("base", "ingest")
            for i, width in enumerate((1, 3, 6, 3, 1), 1)
        ]
    require(len(rows) == 4 + 2 * len(plan), "stage count")
    table = []
    keys = [
        "notice",
        "balance",
        "ticket",
        "notice",
        "balance",
        "notice",
        "ticket",
        "notice",
        "balance",
        "notice",
    ]
    seen = set()
    for i, (label, width) in enumerate(plan):
        start, stage = rows[1 + 2 * i : 3 + 2 * i]
        require(
            start["start_stage"] == stage["stage"] == label
            and start["width"] == stage["width"] == width,
            label,
        )
        attempts = stage["attempts"]
        require(len(attempts) == stage["count"], label)
        if label.startswith("steady"):
            require(
                stage["seconds"] >= 299.99
                and len(attempts) >= width
                and len(attempts) % width == 0,
                label,
            )
        else:
            require(len(attempts) == (100 if i else 10), label)
        require(stage["ingested"] == (4 if label.startswith("ingest") else 0), label)
        require(stage["after"]["backlog"] == stage["after"]["pending"] == 0, label)
        inference = stage["local_inference"]
        require(
            inference["error"] == 0 and min(inference["e5"], inference["bge"]) > 0,
            label,
        )
        for j, row in enumerate(attempts):
            require(
                row["turn_id"] not in seen
                and row["trace_id"]
                and row["state"] == "published"
                and row["approved"] == 1,
                label,
            )
            seen.add(row["turn_id"])
            require(row["index"] == j and row["key"] == keys[j % 10], label)
            require(
                row["successful"] == row["tool_count"] == int(row["key"] == "balance"),
                label,
            )
            require(
                0 <= row["elapsed_ms"] <= 120000
                and min(row["wait_ms"], row["execution_ms"]) >= 0,
                label,
            )
        require(stage["tools"] == sum(r["tool_count"] for r in attempts), label)
        for metric, field, pct in (
            ("p50", "elapsed_ms", 50),
            ("p95", "elapsed_ms", 95),
            ("queue_p95", "wait_ms", 95),
            ("execution_p95", "execution_ms", 95),
            ("trace_p95", "duration_ms", 95),
        ):
            value = sorted(r[field] for r in attempts)[
                ceil(len(attempts) * pct / 100) - 1
            ]
            require(value == stage[metric], label + " " + metric)
        peak = stage["sampled_max"]
        table.append(
            {
                **{
                    k: stage[k]
                    for k in (
                        "stage",
                        "width",
                        "count",
                        "seconds",
                        "p50",
                        "p95",
                        "queue_p95",
                        "execution_p95",
                        "trace_p95",
                        "goodput",
                        "tools",
                        "ingested",
                        "drain_s",
                    )
                },
                "retrieval_p95": stage["role_p95"]["retrieval"],
                "peak_connections": peak["connections"],
                "peak_queued": peak["queued"],
                "peak_rss_bytes": peak.get("rss_bytes"),
            }
        )
    return header, table, rows[-3]["refusal_and_next_answer_ms"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("one", "two", "steady", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    baseline = None
    rows = []
    for label, path, workers, steady in (
        ("w1", args.one, 1, False),
        ("w2", args.two, 2, False),
        ("steady", args.steady, 2, True),
    ):
        header, table, recovery = read_run(path, workers, steady)
        signature = {
            k: header[k]
            for k in ("source", "system", "python", "cores", "models", "ort", "reuse")
        }
        if baseline is None:
            baseline = signature
        require(baseline == signature, "Mixed sources or settings")
        print(
            label,
            hashlib.sha256(path.read_bytes()).hexdigest(),
            "recovery_ms",
            recovery,
        )
        rows.extend({"run": label, **row} for row in table)
    with args.output.open("x", encoding="utf8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
