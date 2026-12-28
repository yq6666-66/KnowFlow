"""Archive installed Python notices from the local API container, without binaries."""

import argparse
import base64
import hashlib
import importlib.metadata
import io
import json
import re
import subprocess
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


def collect():
    # Container side. Only read packages in the interpreter's site-packages.
    site = Path("/usr/local/lib/python3.11/site-packages").resolve(strict=True)
    packages = {}
    archive = io.BytesIO()
    with ZipFile(archive, "w", ZIP_DEFLATED) as out:
        for dist in importlib.metadata.distributions(path=[str(site)]):
            key = f"{dist.name}=={dist.version}"
            declared = set(dist.metadata.get_all("License-File", []))
            files, resources = {}, {}
            for item in dist.files or ():
                name = str(item)
                declared_files = {f for f in declared if name.endswith("/" + f)}
                notice = declared_files or re.search(
                    r"licen[sc]e|copying|notice|copyright|third.party",
                    name,
                    re.IGNORECASE,
                )
                if not notice and not re.search(
                    r"^jieba/dict\.txt$|^certifi/cacert\.pem$|\.(ttf|pfb|sfd|afm|so)(\..*)?$",
                    name,
                    re.IGNORECASE,
                ):
                    continue
                if item.suffix in {".py", ".pyc"}:
                    continue
                path = item.locate()
                if ".." in item.parts or not path.resolve(strict=True).is_relative_to(
                    site
                ):
                    raise ValueError(f"unexpected package path in {key}")
                data = path.read_bytes()
                digest = hashlib.sha256(data)
                encoded = base64.urlsafe_b64encode(digest.digest()).decode().rstrip("=")
                if (
                    not item.hash
                    or item.hash.mode != "sha256"
                    or item.hash.value != encoded
                ):
                    raise ValueError(f"RECORD mismatch in {key}: {name}")
                if notice:
                    if not data or b"\0" in data:
                        raise ValueError(f"unexpected notice in {key}: {name}")
                    declared -= declared_files
                    out.writestr(f"{key}/{name}", data)
                    files[name] = digest.hexdigest()
                else:
                    resources[name] = digest.hexdigest()
            if declared or key in packages:
                raise ValueError(f"missing declarations or duplicate package: {key}")
            packages[key] = {"notices": files, "resource_hashes_only": resources}
        if not packages:
            raise ValueError("no packages found")
        out.writestr("manifest.json", json.dumps(packages, indent=2, sort_keys=True))
    sys.stdout.buffer.write(archive.getvalue())


def supplement_jieba(archive, packages, text):
    digest = hashlib.sha256(text).hexdigest()
    expected_dict = "7197c3211ddd98962b036cdf40324d1ea2bfaa12bd028e68faa70111a88e12a8"
    installed = packages["jieba==0.42.1"]["resource_hashes_only"]["jieba/dict.txt"]
    if installed != expected_dict or digest != (
        "18ba0984839f85853b29fadaf992f7dba8fd0ca0fbeae34de2b8735222dc7a37"
    ):
        raise ValueError("unreviewed jieba dictionary or license")
    with ZipFile(archive, "a", ZIP_DEFLATED) as out:
        out.writestr("upstream/jieba-0.42.1/LICENSE", text)
        out.writestr(
            "upstream/jieba-0.42.1/source.json",
            json.dumps(
                {
                    "revision": "1e20c89b66f56c9301b0feed211733ffaa1bd72a",
                    "source": "https://github.com/fxsjy/jieba/blob/v0.42.1/LICENSE",
                    "sha256": digest,
                    "dictionary_sha256": installed,
                },
                indent=2,
            ),
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--jieba-license", type=Path)
    args = parser.parse_args()
    cmd = ["docker", "exec", "-i", "knowflow-api-1", "python", "-I", "-B", "-S", "-"]
    data = subprocess.check_output(cmd, input=Path(__file__).read_bytes())
    archive = io.BytesIO(data)
    with ZipFile(archive) as report:
        if report.testzip():
            raise ValueError("corrupt archive")
        packages = json.loads(report.read("manifest.json"))
    if args.jieba_license:
        supplement_jieba(archive, packages, args.jieba_license.read_bytes())
        print("Added a separate upstream jieba 0.42.1 notice")
    with args.output.open("xb") as dest:
        dest.write(archive.getvalue())
    print(
        "Packages",
        len(packages),
        "notice files",
        sum(len(p["notices"]) for p in packages.values()),
    )
    print("No bundled notice", [k for k, v in packages.items() if not v["notices"]])


if __name__ == "__main__":
    if __file__ == "<stdin>" and sys.platform == "linux":
        collect()
    else:
        main()
