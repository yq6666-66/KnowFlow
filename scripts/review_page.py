"""Build a private, self-contained scoring page. Do not include votes or arm keys."""

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

from review_handoff import MANIFEST, ROOT, digest, read, render, require


def load_facts(pack, blind):
    files = (pack / "manifest.json").read_bytes()
    require(hashlib.sha256(files).hexdigest() == MANIFEST)
    raw = (pack / "annotations.json").read_bytes()
    require(
        hashlib.sha256(raw).hexdigest()
        == json.loads(files)["files"]["annotations.json"]
    )
    labels = json.loads(raw)
    ids = {row["case_id"] for row in blind}
    require(len(ids) == len(labels) == 48 and ids == {x["case_id"] for x in labels})
    return {
        x["case_id"]: {"facts": x["expected_facts"], "boundary": x["boundary"]}
        for x in labels
    }


def build(pack, folder):
    home = ROOT / ".local" / "kf016"
    require(home.resolve() == home and folder.resolve().is_relative_to(home))
    target = folder / "review.html"
    subprocess.run(
        [
            "git",
            "check-ignore",
            "-q",
            "--",
            target.resolve().relative_to(ROOT).as_posix(),
        ],
        cwd=ROOT,
        check=True,
    )
    trial = home / "trial"
    blind = read(trial / "blind.json")
    _, codes = render(blind)
    binding = {"manifest_sha256": MANIFEST, "blind_digest": digest(blind)}
    summary = read(trial / "summary.json")
    require(all(summary[key] == v for key, v in binding.items()))
    sheet = {**binding, "reviewer": "", "votes": codes}
    require(read(home / "vote.blank.json") == sheet)
    payload = {"sheet": sheet, "rows": blind, "labels": load_facts(pack, blind)}
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False).replace(
        "<", r"\u003c"
    )
    template = Path(__file__).with_name("review_page.html").read_text(encoding="utf8")
    require(template.count("__PRIVATE_DATA__") == 1)
    with target.open("x", encoding="utf8", newline="\n") as out:
        out.write(template.replace("__PRIVATE_DATA__", data))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="创建离线盲评工作页，输出仅限当前仓库的 KF-016 私有目录"
    )
    parser.add_argument("pack", type=Path)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    build(args.pack, args.folder)
