"""Create an AstrBot-installable ZIP or refresh the source installation manifests."""

import argparse
import ast
from io import BytesIO
import json
import re
import subprocess
import tomllib
from zipfile import ZipFile

from build_local import MANIFEST, ROOT_NAME, archive, digest, release_files
from sayu_build import ROOT
from sayu_build.artifacts import publish_bytes
from sayu_build.bundle import SHARED
from sayu_build.snapshot import git, safe_name


def release_version(files):
    manifest = json.loads(files[MANIFEST])
    version = manifest["package_version"]
    versions = {manifest["release"], *(m["module_version"] for m in manifest["modules"])}
    (registration,) = (
        node
        for node in ast.walk(ast.parse(files["main.py"]))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "register"
    )
    versions.add(ast.literal_eval(registration.args[3]))
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or versions != {version}:
        raise ValueError("inconsistent Sayu Loader release versions")
    tag = "v" + version
    if re.findall(r"^version: (\S+)$", files["metadata.yaml"].decode(), re.M) != [tag]:
        raise ValueError("metadata.yaml version differs from the release")
    if f"## {tag}" not in files["CHANGELOG.md"].decode().splitlines():
        raise ValueError(f"missing changelog for {tag}")
    return tag


def inputs_for(read, paths):
    inputs = tomllib.loads(read("scripts/sayu_build/inputs.toml").decode())
    shared = [SHARED + name for name in inputs["shared"]]
    host = [*inputs["host"], *inputs["automatic"], *shared]
    tools = [
        *inputs["provision"],
        *shared,
        MANIFEST,
        *("worker/" + name for name in inputs["worker"]),
        *(n for n in paths if n.startswith("scripts/sayu_build/") and n.endswith(".py")),
    ]

    def collect(names):
        if len(set(n.casefold() for n in names)) != len(names) or not all(map(safe_name, names)):
            raise ValueError("duplicate or unsafe release input")
        return {name: read(name) for name in sorted(names)}

    return collect(host), collect(tools)


def installation(host, tools, *, packed):
    files = dict(host)
    files["worker.lock"] = (
        json.dumps({n: digest(data) for n, data in sorted(tools.items())}, indent=2) + "\n"
    ).encode()
    if packed:
        files["worker-sources.zip"] = archive(tools)
    if (
        len(files) > 256
        or sum(map(len, files.values())) > 8 * 1024**2
        or any(len(data) > 1024**2 for data in files.values())
    ):
        raise ValueError("installation exceeds YGL inventory limits")
    return release_files(files, json.loads(files[MANIFEST]))


def install_archive(tree):
    host, tools = inputs_for(tree.read, tree.namelist())
    tag = release_version(host)
    loose = installation(host, tools, packed=False)
    for name in ("release.json", "worker.lock"):
        if tree.read(name) != loose[name]:
            raise ValueError("stale source installation manifest, run build_release.py --sync")
    return f"{ROOT_NAME}-{tag}", archive(installation(host, tools, packed=True))


def sync():
    paths = subprocess.check_output(git(ROOT, "ls-files", "-z")).decode().split("\0")

    def read(name):
        path = ROOT / name
        if path.resolve(strict=True) != path:
            raise ValueError(f"redirected release input: {name}")
        return path.read_bytes()

    host, tools = inputs_for(read, paths)
    release_version(host)
    source = installation(host, tools, packed=False)
    for name in ("worker.lock", "release.json"):
        publish_bytes(ROOT / name, source[name])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sync", action="store_true", help="refresh source-install manifests from the checkout"
    )
    if parser.parse_args().sync:
        sync()
        return
    snapshot = subprocess.check_output(git(ROOT, "archive", "--format=zip", "HEAD"))
    with ZipFile(BytesIO(snapshot)) as tree:
        title, data = install_archive(tree)
    target = ROOT / "dist" / f"{title}.zip"
    publish_bytes(target, data)
    checksum = f"{digest(data)}  {target.name}\n"
    publish_bytes(target.with_suffix(".zip.sha256"), checksum.encode("ascii"))
    print(target)
    print(checksum.strip())


if __name__ == "__main__":
    main()
