"""Inventory a running local Compose candidate without reading application records."""

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(*command):
    return subprocess.check_output(command, cwd=ROOT, encoding="utf-8").strip()


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def service(name, *command):
    return run("docker", "compose", "exec", "-T", name, *command)


def image(name):
    container = run("docker", "compose", "ps", "--quiet", name)
    if not container or len(container.splitlines()) != 1:
        raise ValueError("Expected exactly one running container for " + name)
    return run("docker", "inspect", "--format", "{{.Image}}", container)


def deployed(name, root, local):
    # sha256sum output contains only public image paths. Ignore line ending
    # conversion in Git by comparing running code with actual workspace bytes.
    records = {}
    for line in service(
        name, "find", root, "-type", "f", "-exec", "sha256sum", "{}", ";"
    ).splitlines():
        value, path = line.split(maxsplit=1)
        relative = Path(path).relative_to(root).as_posix()
        if relative == "50x.html" and name == "web":
            records[path] = value
            continue
        if file_hash(local / relative) != value:
            raise ValueError("Image does not match local file " + relative)
        records[path] = value
    return records


def inventory():
    ids = {s: image(s) for s in ("api", "worker", "web", "db")}
    if ids["worker"] != ids["api"]:
        raise ValueError("Runtime images differ")
    backend = deployed("api", "/app/knowflow", ROOT / "backend/knowflow")
    expected = {
        "/app/" + p.removeprefix("backend/")
        for p in run("git", "ls-files", "backend/knowflow").splitlines()
    }
    if set(backend) != expected:
        raise ValueError("Missing or additional backend files")
    frontend = deployed("web", "/usr/share/nginx/html", ROOT / "web/dist")
    models = {
        p: file_hash(ROOT / ".local" / "models" / p)
        for p in (
            "e5/model.onnx",
            "e5/tokenizer.json",
            "bge/model.onnx",
            "bge/tokenizer.json",
            "tessdata/chi_sim.traineddata",
        )
    }
    python = json.loads(
        service(
            "api",
            "python",
            "-c",
            "import importlib.metadata as m,json;print(json.dumps({d.name:d.version for d in m.distributions()}))",
        )
    )
    packages = {s: service(s, "dpkg-query", "-W").splitlines() for s in ("api", "db")}
    packages["web"] = sorted(service("web", "apk", "info", "-v").splitlines())
    if any(image(name) != ref for name, ref in ids.items()):
        raise ValueError("Containers changed during inspection")
    return {
        "scope": "running-images-and-local-inputs",
        "revision": run("git", "rev-parse", "HEAD"),
        "images": ids,
        "models": models,
        "backend": backend,
        "frontend": frontend,
        "python_runtime": python,
        "system_packages": packages,
        "licensing": "unverified",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    doc = inventory()
    with args.output.open("x", encoding="utf8", newline="\n") as f:
        json.dump(doc, f, ensure_ascii=False, sort_keys=True, indent=2)
        f.write("\n")
    print(file_hash(args.output))
