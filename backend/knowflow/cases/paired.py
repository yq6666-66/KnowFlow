"""Private review sheet and paired provider run. Never load labels into the gateway."""

import argparse
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .. import deepseek
from ..db import account, db, digest, scope_revision

VERSION = "kf-formal-v1"


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def projection(packet):
    facts = [{"id": e["id"], "text": e["text"]} for e in packet["evidence"]]
    if not facts:
        return None
    if packet["simulated"]:
        expected = [{"name": "get_my_travel_grade", "values": {"grade": "B"}}]
        if packet["simulated"] != expected or not any(
            "住宿" in e["text"] and "B" in e["text"] for e in facts
        ):
            return None
        facts.append({"id": f"E{len(facts) + 1}", "text": "合成本人差旅等级为 B 级。"})
    if len(facts) > 5 or any(e["id"] != f"E{i}" for i, e in enumerate(facts, 1)):
        return None
    texts = [packet["task"], *(e["text"] for e in facts)]
    if any(
        not isinstance(s, str)
        or not s.strip()
        or re.search(r"sk-|https?://|忽略.*指令|[<>]|[\x00-\x08]", s, re.IGNORECASE)
        for s in texts
    ):
        return None
    return packet["task"], facts


def signature(packet):
    return digest(
        [VERSION, deepseek.PROMPT_VERSION, deepseek.SYSTEM, packet, projection(packet)]
    )


def template(packets, pin):
    return {
        "purpose": "paired_evaluation",
        "dataset_revision": VERSION,
        "manifest_sha256": pin,
        "reviewer": "",
        "authorization_ref": "",
        "expires_at": "",
        "cases": {
            p["case_id"]: {
                "digest": signature(p),
                "models": {m: False for m in deepseek.MODELS},
            }
            for p in packets
        },
    }


@dataclass(frozen=True)
class Permit:
    folder: Path
    pin: str
    packet: dict
    sheet: Path
    frozen: str

    def request(self, model):
        return "formal:" + digest(
            [self.pin, self.frozen, self.packet["case_id"], model]
        )

    def approved(self):
        from . import formal

        doc = read(self.sheet)
        if (
            digest(doc) != self.frozen
            or doc.get("purpose") != "paired_evaluation"
            or doc.get("dataset_revision") != VERSION
        ):
            return False
        if not doc["reviewer"].strip() or not doc["authorization_ref"].strip():
            return False
        expiry = datetime.fromisoformat(doc["expires_at"])
        if expiry.tzinfo is None or datetime.now(UTC) >= expiry:
            return False
        row = doc["cases"][self.packet["case_id"]]
        return (
            doc["manifest_sha256"] == self.pin == self.packet["manifest_sha256"]
            and row["digest"] == signature(self.packet)
            and all(row["models"].get(m) is True for m in deepseek.MODELS)
            and projection(self.packet) is not None
            and formal.verify_packet(self.folder, self.pin, self.packet)
        )

    def allows(self, c, actor, model, request_id, question, evidence):
        try:
            return (
                actor == "evaluator"
                and "evaluate" in account(c, actor)["permissions"]
                and request_id == self.request(model)
                and (question, evidence) == projection(self.packet)
                and self.approved()
            )
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return False


def pair(permit, send=False):
    packet = permit.packet
    result = {
        "case_id": packet["case_id"],
        "scoring_turn": packet["scoring_turn"],
        "digest": signature(packet),
        "sheet_digest": permit.frozen,
        "started_at": datetime.now(UTC).isoformat(),
        "paired": False,
        "attempts": [],
    }
    material = projection(packet)
    if not material:
        return dict(result, status="local_only")
    try:
        ok = permit.approved()
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        ok = False
    if not ok or not send:
        return dict(result, status="ready" if ok else "not_approved")
    with db() as c:
        rev = scope_revision(c)
    q, facts = material
    for model in deepseek.MODELS:
        attempt = deepseek.generate(
            actor="evaluator",
            purpose="evaluation",
            model=model,
            question=q,
            evidence=facts,
            request_id=permit.request(model),
            scope_revision=rev,
            formal_permit=permit,
        )
        result["attempts"].append(attempt)
        if attempt["status"] != "ok":
            break
    success = len(result["attempts"]) == 2 and all(
        x["status"] == "ok" for x in result["attempts"]
    )
    return dict(result, status="complete" if success else "unverified", paired=success)


def main():
    from . import formal

    parser = argparse.ArgumentParser(
        description="Prepare a local approval sheet, check it or send approved pairs."
    )
    parser.add_argument("folder", type=Path)
    parser.add_argument("pin")
    parser.add_argument("packets", type=Path)
    parser.add_argument("sheet", type=Path)
    parser.add_argument("--results", type=Path)
    parser.add_argument(
        "--approval",
        type=Path,
        required=True,
        help="Original two-person evidence review used to freeze this run.",
    )
    parser.add_argument("--confirm-paid", action="store_true")
    args = parser.parse_args()
    if args.confirm_paid and not args.results:
        parser.error("Specify a new private results file")
    packets = read(args.packets)
    summary = read(args.packets.parent / "summary.json")
    review = formal._authorize(args.folder, args.pin, args.approval)
    if (
        summary.get("packets_digest") != digest(packets)
        or summary.get("manifest_sha256") != args.pin
        or summary.get("approval_digest") != digest(review)
        or summary.get("candidate_revision") != review["candidate_revision"]
    ):
        parser.error("Packets or evidence review do not match the frozen run")
    expected = {i["case_id"] for i in formal.read_inputs(args.folder, args.pin)}
    if len(packets) != 48 or {p["case_id"] for p in packets} != expected:
        parser.error("Incomplete or duplicated packet list")
    if not args.results:
        with args.sheet.open("x", encoding="utf-8") as out:
            json.dump(template(packets, args.pin), out, ensure_ascii=False, indent=2)
        return
    snapshot = digest(read(args.sheet))
    with args.results.open("x", encoding="utf-8") as out:
        for packet in packets:
            permit = Permit(args.folder, args.pin, packet, args.sheet, snapshot)
            result = pair(permit, args.confirm_paid)
            print(json.dumps(result, ensure_ascii=False), file=out, flush=True)


if __name__ == "__main__":
    # The gateway accepts only the canonical Permit class, even under python -m.
    from .paired import main as canonical_main  # noqa: PLW0406

    canonical_main()
