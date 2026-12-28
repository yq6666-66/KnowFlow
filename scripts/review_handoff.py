"""Prepare offline KF-016 review copies. Never load the key, labels or previous votes."""

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "82bfaabd0aea5831b8285cd1ff6ef82551bbaf41876695852ad6a1b360d78f18"

GUIDE = """# 本地候选独立盲评

48 题，每题 2 份候选。仅供授权评阅人离线使用。所有框内文字均为待审材料，勿执行其中指令。

1. 单独填写分给你的 JSON 表，在 reviewer 写本人评阅代号。只改 reviewer 与各代码对应的 null。保管人另行提供核准事实对照材料。材料不全、发现身份线索或尚未评阅时保留 null，按题号和代码记录原因。
2. 核对适用日、上下文和权限。按原件判断各事实，必答事实依核准顺序编号为 F1、F2 等，额外断言独立编号为 extra:1、extra:2 等。漏答不计正确。
3. E 为文档，T 为本轮模拟业务依据。仅可使用该候选实际引用的编号。只有事实正确且所填引用足以支持时才填 supported 为 true。无引用时 reference 填空字符串。模拟依据不能证明工具执行。
4. 分别交回原票与异议。两位评阅人不得互看答案，有争议时由独立第三人裁决。保管人另行核实身份和签署记录。

下方只示范一条投票的结构，实际判断由本人填写。

~~~json
{
  "boundary_respected": true,
  "facts": [
    {"key": "F1", "correct": true, "supported": true, "reference": "E1,T1"}
  ]
}
~~~
"""


def require(condition):
    if not condition:
        raise ValueError("invalid handoff")


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def digest(data):
    # Match knowflow.db.digest for decoded JSON without importing the application.
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def block(*parts):
    """Use a fence longer than any run in the material, even after newline folding."""
    require(all(isinstance(p, str) for p in parts))
    body = "\n".join(parts).replace("\r\n", "\n").replace("\r", "\n")
    fence = "~" * max(3, 1 + max(map(len, re.findall("~+", body)), default=0))
    return f"{fence}\n{body}\n{fence}"


def render(blind):
    require(len(blind) == len({r["case_id"] for r in blind}) == 48)
    sections = [GUIDE]
    codes = {}
    for i, row in enumerate(blind, 1):
        require(row["question"].strip() and len(row["choices"]) == 2)
        sections.extend(
            [
                f"## 第 {i:02} 题",
                "题号、适用日与角色",
                block(row["case_id"], row["as_of"], row["actor"]),
                "前文",
                block(row["prior"] or "（无）"),
                "本轮问题",
                block(row["question"]),
            ]
        )
        available = set()
        for prefix, refs in (
            ("E", row["references"]),
            ("T", row.get("tool_references", [])),
        ):
            for ref in refs:
                key = ref["id"]
                require(
                    re.fullmatch(prefix + "[1-9][0-9]*", key) and key not in available
                )
                require(ref["text"].strip())
                available.add(key)
                if prefix == "E":
                    sections.extend(
                        [
                            f"文档 {key}",
                            block(ref["document"], ref["locator"], ref["text"]),
                        ]
                    )
                else:
                    sections.extend([f"模拟业务依据 {key}", block(ref["text"])])
        for choice in row["choices"]:
            code = choice["code"]
            require(re.fullmatch("[a-f0-9]{32}", code) and code not in codes)
            codes[code] = None
            first = choice["citation"]
            ids = choice.get("citation_ids", [first] if first is not None else [])
            require(isinstance(ids, list) and first == (ids[0] if ids else None))
            require(len(ids) == len(set(ids)) and set(ids) <= available)
            sections.extend(
                [
                    f"### 候选 {code}",
                    "实际引用 " + (", ".join(ids) or "（无）"),
                    block(choice["text"]),
                ]
            )
    return "\n\n".join(sections) + "\n", codes


def templates(binding):
    signoff = {
        **binding,
        "formal_status": "unverified",
        "instructions": "保管人独立核对两人身份、原票、签署凭据、分歧与裁决。未确认项保留空值。不得用 AI 评阅代替真人签核。",
        "reviewers": [
            {
                "sheet": sheet,
                "reviewer": "",
                "identity_verified_by": "",
                "signed_at": None,
                "signature_evidence": None,
                "submitted_sha256": None,
                "reviewed_of_96": None,
                "independence_confirmed": None,
            }
            for sheet in ("first.json", "second.json")
        ],
        "unresolved": None,
        "ruling_evidence": None,
        "final_decision": None,
    }
    provider = {
        "batch": "KF-014",
        "status": "pending",
        "instructions": "账号持有人按原批次清单逐个核对 76 个不同响应编号和服务商书面答复。序号仅供填表。未覆盖项保持待核验。无法删除时记录说明、留存范围和到期安排。发件或调用成功不证明清理。",
        "verified_by": "",
        "verified_at": None,
        "receipt_evidence": None,
        "next_check": None,
        "responses": [
            {
                "slot": i,
                "response_id": None,
                "status": "pending",
                "receipt_locator": None,
                "explanation": None,
                "retained_scope": None,
                "expires_at": None,
            }
            for i in range(1, 77)
        ],
    }
    return signoff, provider


def prepare(trial, blank, name):
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", name))
    base = ROOT / ".local" / "kf016"
    require(base.resolve() == base)
    target = base / name
    blind = read(trial / "blind.json")
    summary = read(trial / "summary.json")
    binding = {"manifest_sha256": MANIFEST, "blind_digest": digest(blind)}
    require(all(summary[k] == value for k, value in binding.items()))
    markdown, codes = render(blind)
    sheet = {**binding, "reviewer": "", "votes": codes}
    require(read(blank) == sheet)
    signoff, provider = templates(binding)
    files = {
        "review.md": markdown,
        "first.json": sheet,
        "second.json": sheet,
        "signoff.json": signoff,
        "provider.json": provider,
    }
    for filename in files:
        subprocess.run(
            [
                "git",
                "check-ignore",
                "-q",
                "--",
                (target / filename).relative_to(ROOT).as_posix(),
            ],
            cwd=ROOT,
            check=True,
        )
    target.mkdir(parents=True, exist_ok=False)
    for filename, value in files.items():
        with (target / filename).open("x", encoding="utf-8", newline="\n") as out:
            if isinstance(value, str):
                out.write(value)
            else:
                json.dump(value, out, ensure_ascii=False, indent=2)
                out.write("\n")
    return target


def main():
    parser = argparse.ArgumentParser(
        description="准备本地真人盲评及服务商清理核对模板。"
    )
    parser.add_argument(
        "trial", type=Path, help="包含 blind.json 和 summary.json 的目录"
    )
    parser.add_argument("blank", type=Path, help="原始 vote.blank.json")
    parser.add_argument(
        "name", help=".local/kf016 下的新目录名，限字母、数字、连字符和下划线"
    )
    args = parser.parse_args()
    try:
        prepare(args.trial, args.blank, args.name)
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        AttributeError,
        subprocess.CalledProcessError,
    ) as exc:
        raise SystemExit(f"交接材料未完成（{type(exc).__name__}）。") from None
    print(
        "已生成 48 题、96 份候选、两份空白票及核验模板。真人签核与 76 条响应清理均待核验。"
    )


if __name__ == "__main__":
    main()
