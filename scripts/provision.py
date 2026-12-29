"""First-run preparation. Execute with -IB in the verified staging directory."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys

if __name__ == "__main__":
    scripts = Path(__file__).resolve().parent
    sys.path[:0] = [str(scripts), str(scripts.parent)]

from build_local import MANIFEST, ROOT, digest, publish_archive, worker_archive
from packages.sayu_loader.sayu import activation
from sayu_build.artifacts import publish_bytes
from sayu_build.downloads import download_reference, download_sample
from sayu_build.environments import prepare_binding
from sayu_build.plugin_profiles import DEFAULT_REQUIREMENTS, check_requirements, sample_locks
from sayu_build.reference import REFERENCE
from sayu_build.snapshot import (
    check_package,
    file_digest,
    safe_name,
    snapshot_directory,
    snapshot_local,
)


def progress(stage):
    (ROOT / "progress").write_text(stage, encoding="ascii")


def local_source(name, plugins, runtime):
    if name == "HelloSayu":
        source = ROOT / "examples/HelloSayu.py"
        requirements = DEFAULT_REQUIREMENTS
    else:
        check_package(name)
        choices = [p for p in (plugins / name, plugins / f"{name}.py") if p.exists()]
        if len(choices) != 1:
            raise ValueError("select exactly one plugin file or directory")
        (source,) = choices
        requirements = plugins / f"{name}.requirements.txt"
        if not requirements.exists():
            requirements = DEFAULT_REQUIREMENTS
    if source.resolve(strict=True) != source or requirements.resolve(strict=True) != requirements:
        raise ValueError("redirected plugin input")
    snapshot = snapshot_directory if source.is_dir() else snapshot_local
    checksum = snapshot(source, name, runtime)
    return {
        "package": name,
        "prefix": "",
        "local_plugin": True,
        "snapshot_sha256": checksum,
    }, requirements


def worker_for(directory, runtime, spec, module, offline, identity):
    """Reuse only a worker made from this exact toolchain, plugin and policy."""
    snapshot = runtime / f"{spec['package']}-{spec['snapshot_sha256']}.zip"
    key = digest(json.dumps([identity, sys.version, spec, offline], sort_keys=True).encode())
    record = directory / "worker.json"
    try:
        previous = json.loads(record.read_bytes())
    except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
        previous = None
    if isinstance(previous, dict) and previous.get("key") == key:
        checksum = previous.get("worker")
        if isinstance(checksum, str) and re.fullmatch("[0-9a-f]{64}", checksum):
            cached = runtime / f"{checksum}.pyz"
            if cached.is_file() and file_digest(cached) == checksum:
                return checksum
    if not REFERENCE.exists():
        progress("reference")
        download_reference()
    progress("worker")
    raw = worker_archive(spec, offline=offline, snapshot=snapshot, module=module)
    checksum = digest(raw)
    publish_archive(runtime / f"{checksum}.pyz", raw)
    publish_bytes(record, json.dumps({"key": key, "worker": checksum}).encode())
    return checksum


def provision(data, options):
    progress("config")
    names, offline = options["plugins"], options["offline"]
    if (
        type(offline) is not bool
        or type(names) is not list
        or not names
        or not all(isinstance(n, str) and n.isidentifier() and safe_name(n) for n in names)
        or len({n.casefold() for n in names}) != len(names)
    ):
        raise ValueError("invalid plugin selection")
    samples = sample_locks()
    (module,) = json.loads((ROOT / MANIFEST).read_bytes())["modules"]
    # Only use extended paths for file I/O. Venv, pip and SQLite also
    # interpret paths as URLs and need ordinary filesystem names.
    runtime = Path(activation.native_path(data / "runtime"))
    plugins = Path(activation.native_path(data / "plugins"))
    bindings = {}
    for name in names:
        directory = data / "profiles" / name
        directory.mkdir(parents=True, exist_ok=True)
        if directory.resolve() != directory:
            raise ValueError("redirected plugin environment")
        if name in samples:
            progress("sample")
            sample = samples[name]
            download_sample(sample, runtime)
            # A bundled sample supplies code, never its optional host grants.
            spec = {k: sample[k] for k in ("package", "prefix", "runtime_mode", "snapshot_sha256")}
            requirements = ROOT / "profiles" / f"{name}-requirements.txt"
        else:
            progress("plugin")
            spec, requirements = local_source(name, plugins, runtime)
        spec["module_id"] = module["module_id"]
        progress("requirements")
        inputs = requirements.read_bytes()
        check_requirements(inputs)
        progress("environment")
        # The parent stages directly under the private cache. The helper
        # sees a disposable LOCALAPPDATA and must not rediscover it.
        depot = ROOT.parent / activation.cache_key(data, name) if os.name == "nt" else None
        exe, env = prepare_binding(directory, inputs, worker=True, stage=ROOT, depot=depot)
        checksum = worker_for(directory, runtime, spec, module, offline, options["identity"])
        bindings[name] = {
            "environment": env["environment"],
            "requirements": env["requirements"],
            "package": spec["package"],
            "snapshot": spec["snapshot_sha256"],
            "worker": checksum,
        }
        if depot is not None and exe.is_relative_to(depot):
            bindings[name]["layout"] = "local"
    return bindings


def path_failure(error):
    if isinstance(error, OSError):
        return activation.path_too_long(error)
    # pip reports some MAX_PATH failures as ENOENT with a specific hint.
    diagnostic = str(error.stderr or error.output or "").lower()
    return any(hint in diagnostic for hint in (
        "winerror 206", "file name too long", "filename too long", "enable-long-paths",
    ))


if __name__ == "__main__":
    if sys.stdin.buffer.read(1) != b"1":
        raise SystemExit("setup owner unavailable")
    request = json.loads((ROOT / "request.json").read_bytes())
    try:
        result = provision(Path(request["data"]), request)
        publish_bytes(ROOT / "ready.json", json.dumps(result).encode())
    except (OSError, subprocess.CalledProcessError) as exc:
        if path_failure(exc):
            progress("path")
        raise
