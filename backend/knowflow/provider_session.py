"""Host operator only. Mount no .env, and accept no credentials over HTTP."""

import getpass
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

PATH = Path("/dev/shm/knowflow-operator/session.json")


def read():
    if os.name != "posix":
        return {}
    try:
        value = json.loads(PATH.read_text(encoding="utf8"))
        if value["expires"] > time.time():
            return value
    except (ValueError, KeyError, OSError, TypeError):
        pass
    return {}


def main():
    if not Path("/dev/shm").is_dir():
        raise SystemExit("Run inside the Linux API container.")
    mode = sys.argv[1] if len(sys.argv) == 2 else ""
    if mode == "off":
        PATH.unlink(missing_ok=True)
        print("DeepSeek session closed.")
        return
    if mode not in ("on", "stdin"):
        raise SystemExit("Use on or off.")
    key = (
        getpass.getpass("DeepSeek API key: ")
        if mode == "on"
        else sys.stdin.readline().strip()
    )
    if not re.fullmatch(r"sk-[a-zA-Z0-9_-]{12,128}", key):
        raise SystemExit("Invalid credential format.")
    PATH.parent.mkdir(mode=0o700, exist_ok=True)
    if (
        PATH.parent.is_symlink()
        or PATH.parent.stat().st_uid != os.getuid()
        or PATH.parent.stat().st_mode & 0o077
    ):
        raise SystemExit("Unsafe operator directory.")
    if read():
        raise SystemExit("A session already exists. Close it first.")
    with tempfile.NamedTemporaryFile(mode="w", dir=PATH.parent, delete=False) as f:
        json.dump({"key": key, "expires": time.time() + 3600, "budget": 5}, f)
    os.replace(f.name, PATH)
    print("Enabled for 60 minutes or until container restart. Shared ceiling: CNY 5.")


if __name__ == "__main__":
    main()
