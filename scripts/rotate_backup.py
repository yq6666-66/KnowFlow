"""Windows-only, current user DPAPI. Restore checks never target the live DB."""

import argparse
import ctypes as ct
import hashlib
import io
import json
import os
import re
import stat
import traceback
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from recovery_drill import ROOT, cluster, docker

STORE = ROOT / ".local" / "managed-backups-v1"
ZONE = timezone(timedelta(hours=8))
SCOPE = "knowflow-public-dpapi-v1"
SQL = """
select json_build_object(
 'version',(select version from policy_state where id=1),
 'turns',(select count(*) from turns),
 'rules',(select count(*) from access_rules),
 'audit',(select count(*) from audit_events),
 'files',(select json_object_agg(storage_key,content_digest order by storage_key)
          from document_versions where storage_key is not null
          and not exists(select 1 from document_cleanups c where c.document_id=document_versions.document_id))
)
"""


class Blob(ct.Structure):
    _fields_ = [("size", ct.c_uint32), ("data", ct.c_void_p)]


def protect(data, decrypt=False):
    raw = ct.create_string_buffer(data)
    src = Blob(len(data), ct.addressof(raw))
    dst = Blob()
    fn = (
        ct.windll.crypt32.CryptUnprotectData
        if decrypt
        else ct.windll.crypt32.CryptProtectData
    )
    if not fn(ct.byref(src), None, None, None, None, 1, ct.byref(dst)):
        raise ct.WinError()
    try:
        return ct.string_at(dst.data, dst.size)
    finally:
        ct.windll.kernel32.LocalFree(ct.c_void_p(dst.data))


def ensure(condition):
    if not condition:
        raise RuntimeError("Backup verification failed. Retain all existing copies.")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def current():
    return json.loads(
        docker(
            "compose",
            "exec",
            "-T",
            "db",
            "psql",
            "-XAt",
            "-U",
            "knowflow",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            SQL,
        )
    )


def capture():
    state = current()
    report = {
        "scope": SCOPE,
        "created": datetime.now(ZONE).isoformat(),
        "id": uuid4().hex,
        "db": state,
    }
    data = io.BytesIO()
    dump = docker(
        "compose",
        "exec",
        "-T",
        "db",
        "pg_dump",
        "-U",
        "knowflow",
        "-Fc",
        "-n",
        "public",
        "--no-owner",
        "--no-privileges",
        "--exclude-table-data=public.auth_sessions",
        "--exclude-table-data=public.access_previews",
        "--exclude-table-data=public.audit_event_grants",
        "knowflow",
    )
    report["dump_sha256"] = sha(dump)
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("db.dump", dump)
        for key, expected in (state["files"] or {}).items():
            ensure(re.fullmatch("[0-9a-f-]{36}", key))
            content = docker(
                "compose",
                "exec",
                "-T",
                "api",
                "python",
                "-c",
                "import os,sys;sys.stdout.buffer.write(os.fdopen(os.open('/data/files/'+sys.argv[1],os.O_RDONLY|os.O_NOFOLLOW),'rb').read())",
                key,
            )
            ensure(sha(content) == expected)
            archive.writestr(key, content)
        archive.writestr("manifest.json", json.dumps(report))
    ensure(current() == state)
    return protect(data.getvalue()), report


def name(report):
    dt = datetime.fromisoformat(report["created"])
    ensure(dt.utcoffset() == timedelta(hours=8))
    ensure(re.fullmatch("[a-f0-9]{32}", report["id"]) and report["scope"] == SCOPE)
    return f"kf-{dt:%Y%m%d}-{report['id']}.dpapi"


def inspect(path, restore=False):
    ensure(path.is_file() and not linked(path))
    with zipfile.ZipFile(io.BytesIO(protect(path.read_bytes(), True))) as archive:
        report = json.loads(archive.read("manifest.json"))
        ensure(path.name == name(report))
        files = report["db"]["files"] or {}
        ensure(len(archive.namelist()) == len(files) + 2)
        for key, expected in files.items():
            ensure(sha(archive.read(key)) == expected)
        dump = archive.read("db.dump")
        ensure(sha(dump) == report["dump_sha256"])
    if restore:
        with cluster() as cid:
            psql = (
                "exec",
                cid,
                "psql",
                "-XAt",
                "-U",
                "postgres",
                "-d",
                "drill",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
            )
            docker(*psql, "create extension vector")
            docker(
                "exec",
                "-i",
                cid,
                "pg_restore",
                "--schema=public",
                "-e",
                "--no-owner",
                "--no-privileges",
                "-U",
                "postgres",
                "-d",
                "drill",
                data=dump,
            )
            ensure(json.loads(docker(*psql, SQL)) == report["db"])
            for table in ("auth_sessions", "access_previews", "audit_event_grants"):
                # Older snapshots predate the temporary audit grant table.
                if docker(*psql, f"select to_regclass('public.{table}')").strip():
                    ensure(
                        docker(*psql, f"select count(*) from public.{table}").strip()
                        == b"0"
                    )
    return report


def linked(path):
    return bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def expired(created, now):
    return now.astimezone(ZONE) - datetime.fromisoformat(created) >= timedelta(days=7)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rotate", action="store_true")
    opts = parser.parse_args()
    os.chdir(ROOT)
    ensure(os.name == "nt" and not linked(ROOT) and not linked(STORE.parent))
    STORE.mkdir(exist_ok=True)
    ensure(not linked(STORE) and STORE.resolve() == STORE)
    history = STORE / "history.jsonl"
    if os.path.lexists(history):
        ensure(
            history.is_file() and not linked(history) and history.stat().st_nlink == 1
        )
    encrypted, report = capture()
    target = STORE / name(report)
    with target.open("xb") as stream:
        stream.write(encrypted)
        stream.flush()
        os.fsync(stream.fileno())
    ensure(inspect(target, restore=True) == report)
    removed = []
    if opts.rotate:
        now = datetime.now(ZONE)
        for old in STORE.glob("kf-*.dpapi"):
            if (
                old == target
                or linked(old)
                or not re.fullmatch(r"kf-\d{8}-[a-f0-9]{32}\.dpapi", old.name)
            ):
                continue
            previous = inspect(old)
            if (
                expired(previous["created"], now)
                and not linked(old)
                and old.resolve().parent == STORE
            ):
                old.unlink()
                removed.append(previous["id"])
    receipt = {
        "created": report["created"],
        "file": target.name,
        "sha256": sha(encrypted),
        "files": len(report["db"]["files"] or {}),
        "turns": report["db"]["turns"],
        "revision": report["db"]["version"],
        "restore": True,
        "removed": removed,
    }
    with history.open("a", encoding="utf8") as stream:
        print(json.dumps(receipt), file=stream)
    print(json.dumps(receipt))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # pythonw has no console. Do not persist command lines, SQL, or stderr.
        if STORE.exists() and not linked(STORE.parent) and not linked(STORE):
            with (STORE / f"failure-{uuid4().hex}.json").open(
                "x", encoding="utf8"
            ) as f:
                json.dump(
                    {
                        "at": datetime.now(ZONE).isoformat(),
                        "error": type(exc).__name__,
                        "exit_code": getattr(exc, "returncode", None),
                        "location": [
                            [Path(frame.filename).name, frame.name, frame.lineno]
                            for frame in traceback.extract_tb(exc.__traceback__)
                        ],
                    },
                    f,
                )
        raise
