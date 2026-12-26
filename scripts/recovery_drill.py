"""A03/T15. Two ephemeral offline PostgreSQL clusters, synthetic fixtures only.

Run with Python 3.11 and Docker after building the KnowFlow runtime locally.
No host database URL, user file, network service, or stored backup is accepted.
"""

import hashlib
import inspect
import json
import re
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PG = "pgvector/pgvector:pg17@sha256:5b07d56d9dff59b4dcfa6bb385f1870c9c4a2f30389bab4444e8d361e0739061"
APP = "knowflow-runtime:0.1.0"


def docker(*args, data=b""):
    return subprocess.run(
        ["docker", *args], input=data, stdout=subprocess.PIPE, check=True, timeout=120
    ).stdout


@contextmanager
def cluster():
    # No published ports, host volumes or Compose resources. The only peer is
    # the ephemeral verification process joining this exact network namespace.
    cid = (
        docker(
            "run",
            "--rm",
            "--pull=never",
            "-d",
            "--network=none",
            "--tmpfs",
            "/var/lib/postgresql/data:rw,size=256m",
            "-e",
            "POSTGRES_HOST_AUTH_METHOD=trust",
            "-e",
            "POSTGRES_DB=drill",
            PG,
        )
        .decode()
        .strip()
    )
    if not re.fullmatch("[a-f0-9]{64}", cid):
        raise RuntimeError("Unexpected container ID")
    try:
        for _ in range(40):
            readiness = subprocess.run(
                [
                    "docker",
                    "exec",
                    cid,
                    "pg_isready",
                    "-q",
                    "-h",
                    "127.0.0.1",
                    "-U",
                    "postgres",
                    "-d",
                    "drill",
                ],
                timeout=10,
                check=False,
            )
            if readiness.returncode == 0:
                yield cid
                return
            time.sleep(0.5)
        raise RuntimeError("Isolated cluster unavailable")
    finally:
        docker("stop", "-t", "5", cid)


def fixture(phase, state):
    # Runs only inside the offline app container.
    import base64
    import hashlib
    import os
    from datetime import timedelta
    from pathlib import Path

    from knowflow import (
        chat,
        db,
        dispatcher,
        export_policy,
        knowledge,
        management,
        retrieval,
        seed,
    )

    def check(condition, label):
        if not condition:
            raise RuntimeError("Remain isolated: " + label)

    def blocked(fn, *args):
        from fastapi import HTTPException

        try:
            fn(*args)
        except HTTPException as exc:
            check(exc.status_code == 404, fn.__name__)
        else:
            raise RuntimeError("Unexpected visibility: " + fn.__name__)

    check(
        os.environ["DATABASE_URL"] == "postgresql://postgres@127.0.0.1:5432/drill",
        "database",
    )
    root = Path("/tmp/drill-files")
    root.mkdir()
    owner = {"user_id": "maintainer"}
    actors = ("employee", "maintainer")
    model = "deepseek-flash"
    day = retrieval.today()
    tomorrow = day + timedelta(days=1)

    def review(version, enable):
        rules = (
            [{"scope_id": "version", "model": model, "effect": "allow"}]
            if enable
            else []
        )
        body = export_policy.Decision(
            request_id=db.uid(),
            expected_revision=0 if enable else 1,
            synthetic=enable,
            rules=rules,
        )
        knowledge.update_export_review(version, body, owner)

    def revisions():
        with db.db() as c:
            return db.scope_revision(c)

    if phase == "baseline":
        seed.initialize()
        with db.db() as c:
            rows = c.execute("""SELECT DISTINCT ON(v.version_id) d.kb_id,v.document_id,
                v.version_id,v.filename,c.chunk_id,v.storage_key
                FROM document_versions v JOIN documents d USING(document_id)
                JOIN chunks c USING(version_id) WHERE d.kb_id<>'eval'
                ORDER BY v.version_id,c.ordinal""").fetchall()
            check(len(rows) == 4, "fixture count")
            docs = {row["filename"].rsplit(".", 1)[-1]: row for row in rows}
            c.execute(
                "UPDATE document_versions SET effective_to=%s WHERE version_id=%s",
                (tomorrow, docs["xlsx"]["version_id"]),
            )
        review(docs["docx"]["version_id"], True)
        turns = {}
        for actor in actors:
            sid = chat.start(actor)["session_id"]
            q = chat.Question(
                question="去上海出差，住宿上限是多少？提前几天申请？帮我起草申请。",
                request_id=db.uid(),
            )
            tid = chat.send(sid, q, actor)["turn_id"]
            dispatcher.dispatch(dispatcher.take())
            answer = chat.turn(tid, actor)
            check(
                answer["state"] == "published" and answer.get("draft"), "draft baseline"
            )
            refs = [
                x["citation_id"] for x in answer["citations"] if x["kind"] == "document"
            ]
            check(len(refs) >= 2, "source references")
            turns[actor] = {
                "tid": tid,
                "sid": sid,
                "did": answer["draft"]["draft_id"],
                "refs": refs,
            }
        return {
            "docs": docs,
            "turns": turns,
            "revision": revisions(),
            "date": day.isoformat(),
            "files": {
                p.name: base64.b64encode(p.read_bytes()).decode()
                for p in root.iterdir()
            },
        }

    check(day.isoformat() == state["date"], "day changed")
    docs = state["docs"]
    for name, payload in state["files"].items():
        check(Path(name).name == name, "unexpected storage key")
        (root / name).write_bytes(base64.b64decode(payload, validate=True))
    with db.db() as c:
        originals = c.execute(
            "SELECT storage_key,content_digest FROM document_versions"
        ).fetchall()
        check(len(originals) == len(state["files"]), "incomplete original set")
        for row in originals:
            body = (root / row["storage_key"]).read_bytes()
            check(
                hashlib.sha256(body).hexdigest() == row["content_digest"],
                "original digest",
            )
        for actor, turn in state["turns"].items():
            check(chat.get_draft(turn["did"], actor), "draft before replay")
            for doc in docs.values():
                check(
                    retrieval.fetch_chunk(c, actor, doc["chunk_id"]),
                    "missing source before replay",
                )
        check(
            export_policy.eligible(c, docs["docx"]["chunk_id"], model),
            "missing original grant",
        )
    check(revisions() == state["revision"], "wrong snapshot")
    commands = [
        {
            "kind": "revoke_read",
            "kb_id": "hr",
            "subject_type": "department",
            "subject_id": "employee",
        },
        {"kind": "withdraw_export", "version_id": docs["docx"]["version_id"]},
        {"kind": "delete_document", "document_id": docs["md"]["document_id"]},
    ]
    if phase == "restore":
        # Intentionally truncate the change manifest. Reject before invoking
        # any application operation. Neither outcome starts a web service.
        def complete(events):
            return [event["command"] for event in events] == commands and [
                event["revision"] for event in events
            ] == list(range(state["revision"] + 1, state["watermark"] + 1))

        check(not complete(state["events"][:-1]), "incomplete replay accepted")
        check(complete(state["events"]), "manifest missing or out of order")
        commands = [event["command"] for event in state["events"]]

    events = []
    for command in commands:
        action = command["kind"]
        if action == "revoke_read":
            data = management.Grant(
                request_id=db.uid(),
                kb_id=command["kb_id"],
                subject_type=command["subject_type"],
                subject_id=command["subject_id"],
                action="read",
                effect="remove",
            )
            preview = management.preview(data, "admin")
            management.change(
                management.Apply(
                    request_id=db.uid(),
                    preview_id=preview["preview_id"],
                    scope_revision=preview["scope_revision"],
                ),
                "admin",
            )
        elif action == "withdraw_export":
            review(command["version_id"], False)
        else:
            did = command["document_id"]
            preview = knowledge.deletion_preview(
                did, knowledge.RequestId(request_id=db.uid()), owner
            )
            knowledge.delete_document(
                did,
                knowledge.DeleteRequest(
                    request_id=db.uid(),
                    preview_id=preview["preview_id"],
                    expected_revision=preview["revision"],
                ),
                owner,
            )
            with db.db() as c:
                check(knowledge.cleanup_one(c), "cleanup task missing")
        events.append({"command": command, "revision": revisions()})
    if phase == "restore":
        check(events == state["events"], "watermark divergence")

    # Move the application date, not the machine clock or document expiry.
    retrieval.today = knowledge.today = export_policy.today = chat.today = lambda: (
        tomorrow
    )
    with db.db() as c:
        check(not (root / docs["md"]["storage_key"]).exists(), "deleted original")
        check(
            not c.execute(
                "SELECT 1 FROM chunks WHERE version_id=%s", (docs["md"]["version_id"],)
            ).fetchone(),
            "deleted chunks",
        )
        check(
            not export_policy.eligible(c, docs["docx"]["chunk_id"], model),
            "withdrawn model permission",
        )
        for actor in actors:
            for ext in ("md", "xlsx"):
                check(
                    not retrieval.fetch_chunk(c, actor, docs[ext]["chunk_id"]),
                    "deleted or expired chunk",
                )
            check(
                retrieval.fetch_chunk(c, actor, docs["docx"]["chunk_id"]),
                "valid control missing",
            )
            balance = retrieval.fetch_chunk(c, actor, docs["pdf"]["chunk_id"])
            check(bool(balance) == (actor == "maintainer"), "department revocation")
            for kb, query, visible in [
                ("travel", "上海住宿", False),
                ("hr", "年假", actor == "maintainer"),
                ("it", "客户端", True),
            ]:
                hits = retrieval.search(c, actor, query, [kb], rerank=False)
                check(bool(hits) == visible, "search visibility " + kb)
            turn = state["turns"][actor]
            blocked(
                knowledge.preview_version, docs["md"]["version_id"], {"user_id": actor}
            )
            blocked(chat.get_draft, turn["did"], actor)
            for ref in turn["refs"]:
                blocked(chat.get_source, ref, actor)
            result = chat.turn(turn["tid"], actor)
            check(not result.get("claims") and not result.get("draft"), "stale claims")
            history = chat.history(turn["sid"], actor)["items"]
            answers = [m["result"] for m in history if m["origin"] == "assistant"]
            check(
                len(answers) == 1 and answers[0]["visibility"] == "hidden",
                "old answer in history",
            )
            check(
                not answers[0].get("citations") and not answers[0].get("draft"),
                "history projection",
            )
        blocked(
            knowledge.preview_version,
            docs["xlsx"]["version_id"],
            {"user_id": "employee"},
        )
        blocked(
            knowledge.preview_version,
            docs["pdf"]["version_id"],
            {"user_id": "employee"},
        )
        check(
            not c.execute("SELECT 1 FROM deepseek_attempts").fetchone(),
            "unexpected provider attempt",
        )
    return {
        "events": events,
        "watermark": revisions(),
        "originals": len(originals),
        "actors": len(actors),
        "old_citations": sum(len(t["refs"]) for t in state["turns"].values()),
    }


def run_app(cid, phase, state, runtime):
    code = (
        "import json\n"
        + inspect.getsource(fixture)
        + "\n"
        + "print(json.dumps(fixture("
        + repr(phase)
        + ","
        + repr(state)
        + ")))\n"
    )
    out = docker(
        "run",
        "--rm",
        "--pull=never",
        "-i",
        "--network=container:" + cid,
        "--mount",
        f"type=bind,source={ROOT / 'backend' / 'knowflow'},target=/app/knowflow,readonly",
        "-e",
        "DATABASE_URL=postgresql://postgres@127.0.0.1:5432/drill",
        "-e",
        "KF_DEEPSEEK_ENABLED=0",
        "-e",
        "KF_FILES=/tmp/drill-files",
        "-e",
        "KF_MODELS=/tmp/offline",
        runtime,
        "python",
        "-",
        data=code.encode(),
    )
    return json.loads(out)


def source_hash():
    package = ROOT / "backend" / "knowflow"
    checksum = hashlib.sha256()
    for path in sorted(package.rglob("*")):
        if path.suffix in {".py", ".sql"}:
            checksum.update(path.relative_to(package).as_posix().encode())
            checksum.update(path.read_bytes())
    return checksum.hexdigest()


def main():
    runtime = docker("image", "inspect", "-f", "{{.Id}}", APP).decode().strip()
    fingerprint = source_hash()
    with cluster() as origin:
        state = run_app(origin, "baseline", {}, runtime)
        dump = docker("exec", origin, "pg_dump", "-U", "postgres", "-d", "drill", "-Fc")
        state.update(run_app(origin, "source", state, runtime))
    with cluster() as restored:
        docker(
            "exec",
            "-i",
            restored,
            "pg_restore",
            "-U",
            "postgres",
            "-d",
            "drill",
            "--exit-on-error",
            "--single-transaction",
            data=dump,
        )
        result = run_app(restored, "restore", state, runtime)
    if fingerprint != source_hash():
        raise RuntimeError(
            "Source changed during the drill. Repeat with a stable candidate."
        )
    result["events"] = [
        {"kind": e["command"]["kind"], "revision": e["revision"]}
        for e in result["events"]
    ]
    print(
        json.dumps(
            {
                "snapshot_bytes": len(dump),
                "runtime": runtime,
                "source_sha256": fingerprint,
                "snapshot_sha256": hashlib.sha256(dump).hexdigest(),
                "source_revision": state["revision"],
                "incomplete_manifest": "blocked",
                "provider_attempts": 0,
                "public_access": "never enabled",
                **result,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
