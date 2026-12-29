"""Build a portable source kit from HEAD. Never publish machine-bound installs."""

import ast
from io import BytesIO
import json
import re
import subprocess
import tomllib
from zipfile import ZipFile

from build_local import MANIFEST, archive, digest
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


def builder_archive(tree):
    inputs = tomllib.loads(tree.read("scripts/sayu_build/inputs.toml").decode())
    names = [
        *inputs["builder"],
        *inputs["host"],
        *(SHARED + name for name in inputs["shared"]),
        *("worker/" + name for name in inputs["worker"]),
        *(
            name
            for name in tree.namelist()
            if name.startswith("scripts/sayu_build/") and name.endswith(".py")
        ),
    ]
    if len(set(n.casefold() for n in names)) != len(names) or not all(map(safe_name, names)):
        raise ValueError("duplicate or unsafe builder input")
    files = {name: tree.read(name) for name in names}
    title = f"sayu-loader-{release_version(files)}-builder"
    return title, archive({f"{title}/{name}": data for name, data in files.items()})


def main():
    snapshot = subprocess.check_output(git(ROOT, "archive", "--format=zip", "HEAD"))
    with ZipFile(BytesIO(snapshot)) as tree:
        title, data = builder_archive(tree)
    target = ROOT / "dist" / f"{title}.zip"
    publish_bytes(target, data)
    checksum = f"{digest(data)}  {target.name}\n"
    publish_bytes(target.with_suffix(".zip.sha256"), checksum.encode("ascii"))
    print(target)
    print(checksum.strip())


if __name__ == "__main__":
    main()
