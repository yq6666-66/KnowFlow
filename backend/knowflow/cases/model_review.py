"""Offline review of frozen gateway results. No gateway execution or live model queries."""

import argparse
import json
import re
import secrets
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from ..db import digest
from ..deepseek import MODELS
from . import formal, formal_review, paired
from .formal_run import write
from .holdout import require

# Do not expose vendor names in either a generated response or its context.
_IDENTITY = re.compile(r"deep[\s_-]*seek|深度求索|flash|v4[\s_-]*pro", re.IGNORECASE)


def _valid(attempt, evidence):
    ids = attempt.get("citation_ids")
    text = attempt.get("generated_text")
    return (
        attempt.get("status") == "ok"
        and isinstance(attempt.get("attempt_id"), str)
        and attempt["attempt_id"].strip()
        and isinstance(text, str)
        and text.strip()
        and len(text) <= 450
        and not re.search(r"https?://|sk-|[\x00-\x08\x0b-\x1f<>]", text, re.IGNORECASE)
        and isinstance(ids, list)
        and ids
        and len(set(ids)) == len(ids)
        and set(ids) <= evidence
    )


def _permitted(sheet, packet, started):
    if not (
        sheet["reviewer"].strip()
        and sheet["authorization_ref"].strip()
        and sheet["expires_at"]
    ):
        return False
    start = datetime.fromisoformat(started)
    end = datetime.fromisoformat(sheet["expires_at"])
    return (
        start.tzinfo is not None
        and end.tzinfo is not None
        and start < end
        and start <= datetime.now(UTC)
        and all(
            sheet["cases"][packet["case_id"]]["models"].get(m) is True for m in MODELS
        )
    )


def _pair(packet, row, sheet):
    material = paired.projection(packet)
    if row is None:
        return "missing", None
    if not material:
        return "local_only", None
    if not _permitted(sheet, packet, row["started_at"]):
        return "no_permission", None
    if (
        row["status"] != "complete"
        or row["paired"] is not True
        or len(row["attempts"]) != 2
    ):
        return "incomplete", None
    question, facts = material
    allowed = {r["id"] for r in facts}
    if not all(_valid(attempt, allowed) for attempt in row["attempts"]):
        return "invalid_response", None
    if any(
        _IDENTITY.search(text)
        for text in [
            question,
            *(x["text"] for x in facts),
            *(x["generated_text"] for x in row["attempts"]),
        ]
    ):
        return "identity_disclosed", None
    return "available", {
        "task": question,
        "references": facts,
        "choices": {
            a["model"]: {"text": a["generated_text"], "citation_ids": a["citation_ids"]}
            for a in row["attempts"]
        },
    }


def _results(data, packets, sheet):
    """Reject mixed runs or duplicate receipts. Keep gaps and failures in the cohort."""
    expected = {p["case_id"]: p for p in packets}
    require(len(expected) == len(packets) and sheet["cases"].keys() == expected.keys())
    snapshot = digest(sheet)
    receipts = set()
    rows = {}
    for line in data.decode("utf-8-sig").splitlines():
        row = json.loads(line)
        cid = row["case_id"]
        require(cid in expected and cid not in rows)
        packet = expected[cid]
        require(
            type(row["scoring_turn"]) is int
            and row["scoring_turn"] == packet["scoring_turn"]
            and row["digest"] == paired.signature(packet)
            and row["sheet_digest"] == snapshot
            and type(row["paired"]) is bool
            and isinstance(row["attempts"], list)
            and len(row["attempts"]) <= 2
        )
        for i, attempt in enumerate(row["attempts"]):
            require(
                attempt["model"] in MODELS
                if len(row["attempts"]) == 1
                else attempt["model"] == MODELS[i]
            )
            receipt = attempt.get("attempt_id")
            if receipt:
                require(receipt not in receipts)
                receipts.add(receipt)
        rows[cid] = row
    pool = {}
    coverage = {}
    for cid, packet in expected.items():
        require(sheet["cases"][cid]["digest"] == paired.signature(packet))
        row = rows.get(cid)
        reason, item = _pair(packet, row, sheet)
        coverage[cid] = {
            "reason": reason,
            "gateway_status": row["status"] if row else None,
            "attempt_status": {a["model"]: a["status"] for a in row["attempts"]}
            if row
            else {},
        }
        if item:
            pool[cid] = item
    return pool, coverage


def collect(folder, pin, trial, approval, sheet_path, results):
    """Check the original approval, packet order, scoped sources and per-packet approval."""
    review = formal._authorize(folder, pin, approval)
    summary = paired.read(trial / "summary.json")
    packets = paired.read(trial / "packets.json")
    sheet = paired.read(sheet_path)
    require(
        summary["manifest_sha256"] == sheet["manifest_sha256"] == pin
        and summary["approval_digest"] == digest(review)
        and summary["candidate_revision"] == review["candidate_revision"]
        and summary["packets_digest"] == digest(packets)
        and sheet["purpose"] == "paired_evaluation"
        and sheet["dataset_revision"] == paired.VERSION
        and [p["case_id"] for p in packets]
        == [t["case_id"] for t in formal.read_inputs(folder, pin)]
        and all(formal.verify_packet(folder, pin, p) for p in packets)
    )
    data = results.read_bytes()
    pool, coverage = _results(data, packets, sheet)
    return pool, {
        "manifest_sha256": pin,
        "trial_digest": digest(summary),
        "sheet_digest": digest(sheet),
        "results_sha256": sha256(data).hexdigest(),
        "coverage": coverage,
        "available": len(pool),
        "total": len(packets),
    }


def prepare(target, pool, run):
    rng = secrets.SystemRandom()
    ids = list(pool)
    rng.shuffle(ids)
    left = [i % 2 for i in range(len(pool))]
    if rng.randrange(2):
        left = [1 - i for i in left]
    rng.shuffle(left)
    blind = []
    key = {}
    for cid, side in zip(ids, left, strict=True):
        pair = pool[cid]
        choices = []
        for arm in (MODELS[side], MODELS[1 - side]):
            code = secrets.token_hex(16)
            key[code] = {"case_id": cid, "arm": arm}
            choices.append({"code": code, **pair["choices"][arm]})
        blind.append({**pair, "choices": choices})
    require(len(key) == 2 * len(pool))
    summary = {**run, "blind_digest": digest(blind), "key_digest": digest(key)}
    target.mkdir(exist_ok=False)
    write(target, "blind.json", blind)
    write(target, "key.json", key)
    write(target, "summary.json", summary)
    write(target, "blank.json", formal_review.vote_template(target, summary))


def _checked_key(target, pool, run):
    summary = paired.read(target / "summary.json")
    blind = paired.read(target / "blind.json")
    key = paired.read(target / "key.json")
    require(
        summary == {**run, "blind_digest": digest(blind), "key_digest": digest(key)}
    )
    seen = set()
    used = set()
    for row in blind:
        choices = row["choices"]
        require(len(choices) == 2)
        cid = key[choices[0]["code"]]["case_id"]
        require(cid in pool and cid not in seen)
        seen.add(cid)
        original = pool[cid]
        require(row == {**original, "choices": choices})
        for choice in choices:
            code = choice["code"]
            require(code not in used and key[code]["case_id"] == cid)
            used.add(code)
            require(choice == {"code": code, **original["choices"][key[code]["arm"]]})
    require(seen == pool.keys() and used == key.keys())
    return summary, key


def score(target, pool, run, labels, submissions, rulings=None):
    summary, key = _checked_key(target, pool, run)
    require({l["case_id"] for l in labels} == run["coverage"].keys())
    for ballot in [*submissions] + ([rulings] if rulings else []):
        require(ballot["votes"].keys() == key.keys())
        for code, vote in ballot["votes"].items():
            if vote is None:
                continue
            source = key[code]
            cited = pool[source["case_id"]]["choices"][source["arm"]]["citation_ids"]
            for assertion in vote["facts"]:
                if assertion["supported"]:
                    require(assertion["reference"] in cited)
    report = formal_review.aggregate(
        labels,
        key,
        summary,
        submissions,
        rulings,
        arms=MODELS,
        missing=run["coverage"].keys() - pool.keys(),
    )
    # Preserve the minimum known fact denominator even for completely absent responses.
    for arm in report["by_arm"].values():
        required = sum(
            len(label["expected_facts"])
            for label, row in zip(labels, arm["case_results"], strict=True)
            if row["facts"] is None
        )
        arm["citation_support"]["denominator"] += required
        arm["citation_support"]["unresolved_required_facts"] = required
    # A one-sided unresolved vote cannot establish a head-to-head result.
    wins = dict.fromkeys(MODELS, 0)
    ties = 0
    eligible = 0
    for a, b in zip(
        *(report["by_arm"][m]["case_results"] for m in MODELS), strict=True
    ):
        eligible += int(a["answer_eligible"])
        x, y = a["answer_correct"], b["answer_correct"]
        if x is None or y is None:
            continue
        if x == y:
            ties += 1
        else:
            wins[MODELS[0] if x else MODELS[1]] += 1
    return {
        **report,
        **run,
        "scope": "paired_models",
        "paired_answers": {
            "wins": wins,
            "ties": ties,
            "denominator": eligible,
            "missing": eligible - ties - sum(wins.values()),
        },
    }


def main():
    parser = argparse.ArgumentParser(
        description="离线双模型盲评，生成空表或汇总独立评阅。"
    )
    parser.add_argument("folder", type=Path)
    parser.add_argument("pin")
    for key in ("trial", "sheet", "results", "target"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--approval", type=Path, required=True)
    parser.add_argument("--reviews", type=Path, nargs=2)
    parser.add_argument("--rulings", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        pool, run = collect(
            args.folder, args.pin, args.trial, args.approval, args.sheet, args.results
        )
        if not args.reviews:
            require(not args.output and not args.rulings)
            prepare(args.target, pool, run)
        else:
            require(args.output)
            report = score(
                args.target,
                pool,
                run,
                formal._labels(args.folder, args.pin),
                [paired.read(x) for x in args.reviews],
                paired.read(args.rulings) if args.rulings else None,
            )
            write(args.output.parent, args.output.name, report)
        print(
            json.dumps(
                {
                    "available": run["available"],
                    "total": run["total"],
                    "formal_status": "unverified",
                }
            )
        )
    except Exception as exc:  # noqa: BLE001 - keep all payloads and file paths private
        raise SystemExit(f"双模型盲评未完成（{type(exc).__name__}）。") from None


if __name__ == "__main__":
    main()
