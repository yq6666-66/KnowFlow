"""KF-014 response inventory and offline receipt cross-check. No deletion attestation."""

import argparse
import hashlib
import json
import re
import subprocess
from datetime import UTC, date, datetime
from pathlib import Path

from review_handoff import ROOT, require, templates

COUNT = 76
GUIDE = (
    "逐行按 completion_id 对照服务商书面答复。全表 status 保持 pending。"
    "在副本中填写 verified_by、带时区的 verified_at 和 receipt_evidence "
    '（格式为 {"kind":"provider_written_reply","sha256":"书面回执原件的小写 SHA-256"}）。'
    "每条填 receipt_locator 定位原文。未提及填 pending，部分覆盖填 partial，"
    "声称已删除填 deletion_claimed，留存填 retained，拒绝填 refused，含糊填 unclear。"
    "部分、拒绝和含糊项填写 explanation。留存还要填写 retained_scope 和 expires_at"
    "（日期或带时区的时间）。到期仍须复查。复查只核对材料结构和摘要，"
    "答复来源、身份和删除事实均需人工核实。"
)


def unique_fields(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def text(value):
    return isinstance(value, str) and bool(value.strip())


def read_json(raw):
    return json.loads(raw, object_pairs_hook=unique_fields)


def inventory(source):
    raw = source.read_bytes()
    fields = {"model", "utc", "http", "request_id", "server_time", "completion_id"}
    ids = []
    for line in raw.decode("utf-8-sig").splitlines():
        row = read_json(line)
        require(fields <= row.keys() and row["http"] == 200)
        code = row["completion_id"]
        require(text(code) and code.isprintable() and code == code.strip())
        ids.append(code)
    require(len(ids) == len(set(ids)) == COUNT)
    return ids, hashlib.sha256(raw).hexdigest()


def destination(relative):
    base = ROOT / ".local" / "kf016"
    require(not relative.anchor and relative.suffix == ".json")
    require(
        all(re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", p) for p in relative.parts)
    )
    target = base / relative
    require(target.resolve() == target)
    subprocess.run(
        ["git", "check-ignore", "-q", "--", target.relative_to(ROOT).as_posix()],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    return target


def prepare(source, blank, relative):
    ids, pin = inventory(source)
    ledger = read_json(blank.read_bytes())
    require(ledger == templates({})[1])
    ledger["requests_sha256"] = pin
    ledger["review_guide"] = GUIDE
    for row, code in zip(ledger["responses"], ids, strict=True):
        row["response_id"] = code
    result = review(ledger, ids, pin, None)
    target = destination(relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(ledger, out, ensure_ascii=False, indent=2)
        out.write("\n")
    return result


def aware(value):
    if text(value):
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError:
            return None
        if stamp.tzinfo is not None:
            return stamp
    return None


def expiry(value, now):
    stamp = aware(value)
    if stamp:
        return "留存已到期待复查" if stamp <= now else "留存尚未到期"
    if text(value):
        try:
            day = date.fromisoformat(value)
        except ValueError:
            pass
        else:
            return "留存已到期待复查" if day <= now.date() else "留存尚未到期"
    return "留存缺到期安排"


def review(ledger, ids, pin, receipt_sha):
    require(ledger["batch"] == "KF-014" and ledger["status"] == "pending")
    require(ledger["requests_sha256"] == pin and len(ledger["responses"]) == COUNT)
    now = datetime.now(UTC)
    stamp = aware(ledger["verified_at"])
    ready = (
        receipt_sha is not None
        and receipt_sha != pin
        and ledger["receipt_evidence"]
        == {"kind": "provider_written_reply", "sha256": receipt_sha}
        and text(ledger["verified_by"])
        and stamp is not None
        and stamp <= now
    )
    labels = {
        "pending": "未覆盖",
        "partial": "部分覆盖",
        "deletion_claimed": "声称已删除待真人核验",
        "retained": "留存",
        "refused": "拒绝",
        "unclear": "答复不明确",
    }
    counts = dict.fromkeys(labels.values(), 0)
    counts.update(缺核对材料=0, 留存已到期待复查=0, 留存尚未到期=0, 留存缺到期安排=0)
    for i, (row, code) in enumerate(zip(ledger["responses"], ids, strict=True), 1):
        require(
            type(row["slot"]) is int and row["slot"] == i and row["response_id"] == code
        )
        status = row["status"]
        require(status in labels)
        if status != "pending":
            if (
                not ready
                or not text(row["receipt_locator"])
                or (status != "deletion_claimed" and not text(row["explanation"]))
                or (status == "retained" and not text(row["retained_scope"]))
            ):
                counts["缺核对材料"] += 1
                continue
            if status == "retained":
                counts[expiry(row["expires_at"], now)] += 1
        counts[labels[status]] += 1
    return {"响应总数": COUNT, "待人工确认": COUNT, **counts}


def check(source, sheet, receipt=None):
    ids, pin = inventory(source)
    raw = sheet.read_bytes()
    receipt_sha = None
    if receipt is not None:
        original = receipt.read_bytes()
        require(original.strip() and original != raw)
        receipt_sha = hashlib.sha256(original).hexdigest()
        require(receipt_sha != pin)
    return review(read_json(raw), ids, pin, receipt_sha)


def main():
    parser = argparse.ArgumentParser(
        description="仅汇总清理核对材料的覆盖情况，所有结果待人工确认。"
    )
    modes = parser.add_subparsers(dest="mode", required=True)
    create = modes.add_parser("prepare", help="建立本地待核对清单")
    create.add_argument("source", type=Path, help="KF-014 的 requests.jsonl")
    create.add_argument("blank", type=Path, help="交接包内空白的 provider.json")
    create.add_argument(
        "output", type=Path, help="相对 .local/kf016 的新 JSON 文件路径"
    )
    inspect = modes.add_parser(
        "check", help="只读核对清单与书面回执", description=GUIDE
    )
    inspect.add_argument("source", type=Path)
    inspect.add_argument("sheet", type=Path, help="已填清单的实际路径")
    inspect.add_argument(
        "--receipt", type=Path, help="服务商书面答复原件，仅在本地核对摘要"
    )
    args = parser.parse_args()
    try:
        if args.mode == "prepare":
            result = prepare(args.source, args.blank, args.output)
        else:
            result = check(args.source, args.sheet, args.receipt)
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OSError,
        subprocess.CalledProcessError,
    ) as exc:
        raise SystemExit(f"核对未完成（{type(exc).__name__}）。") from None
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
