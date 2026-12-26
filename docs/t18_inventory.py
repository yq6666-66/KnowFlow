"""Reproduce the local T18 dependency inventory without running any package."""

import argparse
import json
import re
from collections import Counter
from hashlib import sha256
from importlib import metadata
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
WEB = ROOT / "web"
PYTHON = ROOT / "backend/.venv/Lib/site-packages"
LOCK = WEB / "package-lock.json"
REQUIREMENTS = ROOT / "backend/requirements.txt"
NOTICE = re.compile(
    r"licen[cs]e|copying|notice|third[-_ ]?party|copyright", re.IGNORECASE
)


def digest(path):
    return sha256(path.read_text(encoding="utf8").encode()).hexdigest()


def table(title, columns, rows):
    lines = [f"## {title}", "", columns, re.sub(r"[^|]+", " --- ", columns)]
    for row in rows:
        cells = [str(v).replace("|", "&#124;").replace("\n", " ") for v in row]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def canonical(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def python_rows():
    pins = {}
    for line in REQUIREMENTS.read_text(encoding="utf8").splitlines():
        if line.strip() and not line.startswith("#"):
            name, version = line.split("==")
            pins[canonical(name)] = version
    local = {}
    for dist in metadata.distributions(path=[str(PYTHON)]):
        key = canonical(dist.name)
        if key in local:
            raise ValueError(f"重复的安装记录 {key}")
        local[key] = dist
    for name in sorted(set(pins) | set(local)):
        pin = pins.get(name)
        dist = local.get(name)
        if dist is None:
            yield name, pin, "未安装", "待核", "—", "—"
            continue
        info = dist.metadata
        classifiers = [
            s for s in info.get_all("Classifier", []) if s.startswith("License ::")
        ]
        declaration = (
            info.get("License-Expression")
            or info.get("License")
            or ", ".join(classifiers)
            or "待核"
        )
        files = dist.files
        count = "待核"
        if files is not None:
            count = sum(
                1
                for item in files
                if ".." not in item.parts
                and NOTICE.search(str(item))
                and item.locate().is_file()
            )
        status = "额外" if pin is None else "相符" if pin == dist.version else "差异"
        yield name, pin or "—", dist.version, declaration, count, status


def package_dirs(folder):
    if not folder.is_dir() or folder.is_symlink():
        return
    for child in folder.iterdir():
        if child.name.startswith(".") or not child.is_dir() or child.is_symlink():
            continue
        if child.name.startswith("@"):
            yield from package_dirs(child)
        elif (child / "package.json").is_file():
            yield child.relative_to(WEB).as_posix()
            yield from package_dirs(child / "node_modules")


def web_rows():
    lock = json.loads(LOCK.read_text(encoding="utf8"))["packages"]
    root = json.loads((WEB / "package.json").read_text(encoding="utf8"))
    installed = set(package_dirs(WEB / "node_modules"))
    for path in sorted((set(lock) | installed) - {""}):
        entry = lock.get(path, {})
        name = path.removeprefix("node_modules/")
        if name in root["dependencies"]:
            role = "直接"
        elif name in root["devDependencies"]:
            role = "直接开发"
        else:
            role = "间接"
        if entry.get("optional"):
            role += "可选"
        version, label = entry.get("version", "—"), entry.get("license", "待核")
        if path not in installed:
            status = "可选未装" if entry.get("optional") else "缺失"
            yield name, role, version, label, "—", "—", "—", status
            continue
        folder = WEB / path
        pkg = json.loads((folder / "package.json").read_text(encoding="utf8"))
        count = sum(
            1 for p in folder.iterdir() if NOTICE.search(p.name) and p.is_file()
        )
        current, declared = pkg.get("version"), pkg.get("license", "待核")
        same = (version, label) == (current, declared)
        status = ("相符" if same else "差异") if entry else "额外"
        yield name, role, version, label, current, declared, count, status


def render():
    python, web = list(python_rows()), list(web_rows())
    sections = [
        "# T18 本地包清单",
        (
            "由 [离线脚本](t18_inventory.py) 生成。判读、来源及未确认项见[依赖与资源](依赖与资源.md)。"
            "声明来自元数据。文件数仅指名称匹配的声明候选文件，不代表授权或复核通过。"
        ),
    ]
    for title, path, columns, rows in [
        (
            "后端",
            REQUIREMENTS,
            "| 包 | 固定版本 | 安装版本 | 本机声明 | 文件数 | 核对 |",
            python,
        ),
        (
            "前端",
            LOCK,
            "| 包 | 类型 | 锁定版本 | 锁定声明 | 安装版本 | 本机声明 | 文件数 | 核对 |",
            web,
        ),
    ]:
        totals = Counter(row[-1] for row in rows)
        counts = "，".join(f"{key} {totals[key]}" for key in sorted(totals))
        summary = (
            f"{len(rows)} 条，{counts}。{path.name} 的 SHA-256 为 `{digest(path)}`。"
        )
        header, body = table(title, columns, rows).split("\n\n", 1)
        sections.extend([header, summary, body])
    return "\n\n".join(sections) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--new", type=Path, help="只创建新清单，不覆盖已有文件")
    args = parser.parse_args()
    text = render()
    if args.new:
        with args.new.open("x", encoding="utf8", newline="\n") as out:
            out.write(text)
        print("已创建新清单，需单独复核差异。")
    elif text != (HERE / "t18-packages.md").read_text(encoding="utf8"):
        raise SystemExit("与记录不符。请用 --new 创建候选清单并逐项核对。")
    else:
        print("本机包记录与 T18 清单一致。此检查不判定分发条件。")


if __name__ == "__main__":
    main()
