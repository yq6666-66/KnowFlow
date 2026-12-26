"""Offline-only inventory. Connect to a local database only for requested index checks or runs."""

import argparse
import json
from collections import Counter
from hashlib import sha256
from pathlib import Path

from .benchmark import benchmark
from .scoring import normalize

# Each row is (both, retrieval-only, answer-only, neither).
# Entries are ordered (call, skip, reject). See 07's locked quotas.
QUOTAS = {
    "TR": ((9, 5, 3), (0, 3, 0), (3, 0, 0), (0, 0, 1)),
    "IT": ((0, 10, 0), (0, 0, 0), (0, 0, 0), (0, 0, 2)),
    "HR": ((5, 1, 3), (0, 1, 0), (1, 0, 0), (0, 0, 1)),
}
FORMATS = {"TR": (6, 4, 8, 2), "IT": (2, 2, 0, 6), "HR": (2, 4, 2, 2)}
EXT = {"PDF": ".pdf", "Word": ".docx", "Excel": ".xlsx", "Markdown": ".md"}


def require(condition):
    if not condition:
        raise ValueError("冻结材料或配额不一致")


def _load(folder: Path, pinned: str):
    index = folder / "manifest.json"
    require(not index.is_symlink() and index.is_file())
    raw = index.read_bytes()
    require(sha256(raw).hexdigest() == pinned)
    manifest = json.loads(raw)
    require(manifest["external_allowed"] is False)
    files = manifest["files"]
    require(len(files) == 6 and {"cases.json", "annotations.json"} <= set(files))
    docs = set(files) - {"cases.json", "annotations.json"}
    require({Path(name).suffix for name in docs} == set(EXT.values()))
    data = {}
    for name, checksum in files.items():
        file = folder / name
        require(file.parent == folder and not file.is_symlink() and file.is_file())
        data[name] = file.read_bytes()
        require(sha256(data[name]).hexdigest() == checksum)
    inputs, labels = (
        json.loads(data["cases.json"]),
        json.loads(data["annotations.json"]),
    )
    require(len(inputs) == len(labels) == 48)
    questions = {normalize(item["question"]) for item in benchmark()}
    require(
        len({r["case_id"] for r in labels})
        == len({r["group_id"] for r in labels})
        == 48
    )
    counts = Counter()
    formats = Counter()
    for task, gold in zip(inputs, labels, strict=True):
        require(task.keys() == {"case_id", "question", "prior", "actor", "as_of"})
        key = normalize(task["question"])
        require(key and key not in questions)
        questions.add(key)
        require(task["case_id"] == gold["case_id"])
        require(gold["scoring_turn"] == 1 + bool(task["prior"]))
        domain = gold["domain"]
        action = gold["expected_action"]
        require(domain in QUOTAS and action in {"call", "skip", "reject"})
        docs_needed = bool(gold["groups"])
        answer = bool(gold["expected_facts"])
        require(
            gold["retrieval_eligible"] is docs_needed
            and gold["answer_eligible"] is answer
        )
        require(len(gold["expected_calls"]) == int(action == "call"))
        for tool in gold["expected_calls"]:
            require(
                tool["subject"] == "self"
                and tool["arguments"]["as_of"] == task["as_of"]
            )
            require(tool["mock_result"]["as_of"] == task["as_of"])
        counts[domain, 2 * int(not docs_needed) + int(not answer), action] += 1
        if docs_needed:
            fmt = gold["primary_format"]
            formats[domain, fmt] += 1
            require(
                all(
                    r["document"] in docs and r["locator"] and r["text"]
                    for r in gold["groups"]
                )
            )
            require(Path(gold["groups"][0]["document"]).suffix == EXT[fmt])
        else:
            require(gold["primary_format"] is None)
    for domain, quotas in QUOTAS.items():
        for i, limits in enumerate(quotas):
            require(
                tuple(counts[domain, i, k] for k in ("call", "skip", "reject"))
                == limits
            )
        require(tuple(formats[domain, fmt] for fmt in EXT) == FORMATS[domain])
    return (
        {name: data[name] for name in sorted(docs)},
        inputs,
        labels,
        {
            "manifest_sha256": pinned,
            "cases": len(labels),
            "retrieval": sum(formats.values()),
            "answers": sum(c for (_, i, _), c in counts.items() if i in (0, 2)),
            "tools": {
                k: sum(c for (_, _, a), c in counts.items() if a == k)
                for k in ("call", "skip", "reject")
            },
            "external_allowed": False,
            "independent_review": "unverified",
        },
    )


def verify(folder: Path, pinned: str):
    """Verify checksums and denominators without returning questions or labels."""
    return _load(folder, pinned)[-1]


def main():
    parser = argparse.ArgumentParser(
        description="复核本地隔离题集清单和配额，仅打印汇总。"
    )
    parser.add_argument("folder", type=Path)
    parser.add_argument("digest")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check-index",
        action="store_true",
        help="本机隔离入库，只核对定位，不运行题目",
    )
    mode.add_argument(
        "--run-to",
        type=Path,
        help="在新目录保存一次本地检索对照，不发布，不调用模型 API",
    )
    args = parser.parse_args()
    try:
        docs, inputs, labels, result = _load(args.folder, args.digest)
        if args.check_index or args.run_to:
            from .isolated import run

            run(docs, inputs, labels, result, args.run_to)
    except Exception as exc:  # noqa: BLE001 - never echo sensitive rows, paths or database errors
        raise SystemExit(
            f"材料、配额或隔离运行核验未通过（{type(exc).__name__}）。"
        ) from None
    print(json.dumps(result))


if __name__ == "__main__":
    main()
