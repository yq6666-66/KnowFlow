"""Integrity-checked, offline formal trial. Candidate files stay outside Git.

The paired gateway receives hashed source packets only. Label loading and
candidate scoring are separate from the code which prepares trial inputs.
"""

import argparse
import json
from collections import Counter
from datetime import date
from hashlib import sha256
from pathlib import Path

from ..parsing import parse_document
from .benchmark import benchmark
from .holdout import EXT, FORMATS, QUOTAS, require
from .scoring import normalize

VERSION = "kf-formal-v1"
_CONTROL = {"cases.json", "annotations.json", "ledger.json", "tasks.json"}


def _raw(folder: Path, name: str, checksum: str):
    path = folder / name
    require(
        Path(name).name == name
        and "\\" not in name
        and ":" not in name
        and not folder.is_symlink()
        and not path.is_symlink()
        and path.is_file()
        and 0 < path.stat().st_size <= 16 * 1024 * 1024
    )
    data = path.read_bytes()
    require(sha256(data).hexdigest() == checksum)
    return data


def _manifest(folder, pinned):
    m = json.loads(_raw(folder, "manifest.json", pinned))
    require(
        m["dataset_revision"] == VERSION
        and m["external_allowed"] is False
        and m["approval_mode"] == "review-per-packet"
        and len(m["documents"]) == 4
        and {Path(p).suffix for p in m["documents"]} == set(EXT.values())
        and set(m["files"]) == set(m["documents"]) | _CONTROL
    )
    return m


def _load(folder, pinned, name):
    return json.loads(_raw(folder, name, _manifest(folder, pinned)["files"][name]))


def read_inputs(folder: Path, pinned: str):
    rows = _load(folder, pinned, "cases.json")
    require(len(rows) == len({x["case_id"] for x in rows}) == 48)
    for x in rows:
        require(
            x.keys() == {"case_id", "question", "prior", "actor", "as_of"}
            and x["actor"] == "evaluator"
        )
        date.fromisoformat(x["as_of"])
        require(
            all(isinstance(v, str) for v in x.values())
            and x["case_id"]
            and x["question"].strip()
        )
    return rows


def read_documents(folder: Path, pinned: str):
    m = _manifest(folder, pinned)
    return {n: _raw(folder, n, m["files"][n]) for n in m["documents"]}


def _projection_tasks(folder, pinned):
    tasks = _load(folder, pinned, "tasks.json")
    require(
        len(tasks) == 48
        and all(
            set(t) == {"case_id", "task"} and 0 < len(t["task"].strip()) <= 100
            for t in tasks
        )
    )
    return {t["case_id"]: t["task"] for t in tasks}


def _source_map(docs):
    sources = {}
    for name, data in docs.items():
        file_pin = sha256(data).hexdigest()
        for fragment in parse_document(name, data):
            if fragment.requires_review or fragment.export_blocked:
                continue
            key = (name, fragment.locator, fragment.text)
            require(key not in sources)
            sources[key] = {
                "document": name,
                "locator": fragment.locator,
                "text": fragment.text,
                "scope_id": fragment.scope_id,
                "source_sha256": file_pin,
            }
    return sources


def _packet(task, pinned, prompt, sources, hits):
    evidence = []
    seen = set()
    for h in hits:
        key = (h["document"], h["locator"], h["text"])
        require(key in sources and key not in seen)
        seen.add(key)
        evidence.append(dict(id=f"E{len(evidence) + 1}", **sources[key]))
    grade = any(
        "住宿" in h["text"]
        and "B级" in h["text"]
        and h["scope_id"].startswith("sheet:")
        for h in evidence
    )
    simulated = []
    if grade and any(word in task["question"] for word in ("酒店", "住宿")):
        simulated = [{"name": "get_my_travel_grade", "values": {"grade": "B"}}]
    require(len(evidence) + len(simulated) <= 5)
    return {
        "case_id": task["case_id"],
        "scoring_turn": 1 + bool(task["prior"]),
        "manifest_sha256": pinned,
        "task": prompt,
        "evidence": evidence,
        "simulated": simulated,
        "as_of": task["as_of"],
    }


def verify_packet(folder: Path, pinned: str, packet: dict) -> bool:
    """Check the source and task, not authorization. The gateway also pins the exact ordered packet."""
    try:
        item = next(
            x for x in read_inputs(folder, pinned) if x["case_id"] == packet["case_id"]
        )
        expected = _packet(
            item,
            pinned,
            _projection_tasks(folder, pinned)[item["case_id"]],
            _source_map(read_documents(folder, pinned)),
            packet["evidence"],
        )
        return json.dumps(packet, sort_keys=True) == json.dumps(
            expected, sort_keys=True
        )
    except (
        ValueError,
        KeyError,
        StopIteration,
        OSError,
        TypeError,
        AttributeError,
        IndexError,
    ):
        return False


def _labels(folder, pinned):
    return _load(folder, pinned, "annotations.json")


def _ledger(folder, pinned):
    rows = _load(folder, pinned, "ledger.json")
    for day, city, currency, value in rows:
        date.fromisoformat(day)
        require(
            city and currency in {"CNY", "USD"} and type(value) is int and value >= 0
        )
    return tuple(tuple(row) for row in rows)


def validate(folder: Path, pinned: str) -> dict:
    """Validate pre-registration separately. Never include labels in returned metadata."""
    tasks = read_inputs(folder, pinned)
    docs = read_documents(folder, pinned)
    sources = _source_map(docs)
    prompts = _projection_tasks(folder, pinned)
    labels = _labels(folder, pinned)
    require(
        len({row["group_id"] for row in labels}) == len(labels) == len(prompts) == 48
    )
    _ledger(folder, pinned)
    known = {normalize(row["question"]) for row in benchmark()}
    counts, formats = Counter(), Counter()
    for t, r in zip(tasks, labels, strict=True):
        key = normalize(t["question"])
        require(key and key not in known and key != normalize(prompts[t["case_id"]]))
        known.add(key)
        require(
            r["case_id"] == t["case_id"] and r["scoring_turn"] == 1 + bool(t["prior"])
        )
        domain = r["domain"]
        action = r["expected_action"]
        require(
            action in ("call", "skip", "reject")
            and len(r["expected_calls"]) == int(action == "call")
        )
        for call in r["expected_calls"]:
            require(
                call["subject"] == "self"
                and call["name"]
                in ("get_my_travel_grade", "get_my_leave_balance", "summarize_travel")
            )
            require(
                call["arguments"]["as_of"] == call["mock_result"]["as_of"] == t["as_of"]
            )
        groups = r["groups"]
        facts = r["expected_facts"]
        require(
            r["retrieval_eligible"] is bool(groups)
            and r["answer_eligible"] is bool(facts)
        )
        require(all(isinstance(f, str) and f.strip() for f in facts))
        counts[domain, 2 * int(not groups) + int(not facts), action] += 1
        fmt = r["primary_format"]
        if groups:
            require(len({g["id"] for g in groups}) == len(groups))
            require(Path(groups[0]["document"]).suffix == EXT[fmt])
            formats[domain, fmt] += 1
            for g in groups:
                require((g["document"], g["locator"], g["text"]) in sources)
        else:
            require(fmt is None)
    for domain, quotas in QUOTAS.items():
        for i, quota in enumerate(quotas):
            require(
                tuple(counts[domain, i, a] for a in ("call", "skip", "reject")) == quota
            )
        require(tuple(formats[domain, fmt] for fmt in EXT) == FORMATS[domain])
    return {
        "dataset_revision": VERSION,
        "manifest_sha256": pinned,
        "cases": len(tasks),
        "retrieval": sum(formats.values()),
        "answers": sum(r["answer_eligible"] for r in labels),
        "tools": dict(Counter(r["expected_action"] for r in labels)),
        "groups": sum(len(r["groups"]) for r in labels),
        "documents": len(docs),
        "external_allowed": False,
        "independent_review": "unverified",
    }


def approval_template(folder, pinned):
    return {
        "manifest_sha256": pinned,
        "reviewers": ["", ""],
        "candidate_revision": "",
        "case_ids": [t["case_id"] for t in read_inputs(folder, pinned)],
        "evidence_verified": False,
        "unresolved": [],
    }


def _authorize(folder, pinned, approval):
    if not approval:
        raise ValueError("未提交复核记录")
    doc = json.loads(approval.read_text(encoding="utf-8-sig"))
    require(isinstance(doc["reviewers"], list))
    people = [p.casefold().strip() for p in doc["reviewers"]]
    require(
        doc["manifest_sha256"] == pinned
        and len(set(people)) == len(people) == 2
        and all(people)
    )
    require(
        doc["evidence_verified"] is True
        and doc["unresolved"] == []
        and doc["candidate_revision"].strip()
    )
    ids = {t["case_id"] for t in read_inputs(folder, pinned)}
    require(len(doc["case_ids"]) == 48 and set(doc["case_ids"]) == ids)
    return doc


def main():
    parser = argparse.ArgumentParser(description="校验本地合成正式题，仅输出汇总。")
    parser.add_argument("folder", type=Path)
    parser.add_argument("digest")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-index", action="store_true")
    mode.add_argument("--approval-template", type=Path)
    mode.add_argument("--run-to", type=Path)
    parser.add_argument("--approval", type=Path)
    args = parser.parse_args()
    folder, pin = args.folder, args.digest
    try:
        result = validate(folder, pin)
        if args.approval_template:
            with args.approval_template.open("x", encoding="utf-8") as stream:
                json.dump(
                    approval_template(folder, pin), stream, ensure_ascii=False, indent=2
                )
        if args.check_index:
            from .isolated import run

            run(
                read_documents(folder, pin),
                read_inputs(folder, pin),
                _labels(folder, pin),
                result,
            )
        if args.run_to:
            from .formal_run import run_trial

            run_trial(folder, pin, args.run_to, args.approval, result)
    except Exception as exc:  # noqa: BLE001 - never print private data
        raise SystemExit(f"正式题核验未完成（{type(exc).__name__}）。") from None
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
