"""Prepare immutable local plugins and derive their YGL command declarations."""

import json
import re
import subprocess
import tempfile
from pathlib import Path
from zipfile import ZipFile

from environments import prepare_environment, selected
from snapshot import file_digest, git, safe_name, write_snapshot, zip_entry


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REQUIREMENTS = ROOT / "profiles/worker-requirements.txt"


def sample_locks():
    return json.loads((ROOT / "profiles/lock.json").read_bytes())


def check_route(route):
    samples = sample_locks()
    reserved = {"help", *samples, *(item["module_id"] for item in samples.values())}
    if (
        not re.fullmatch(r"[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*", route)
        or not safe_name(route)
        or route in reserved
    ):
        raise ValueError(f"invalid or reserved plugin route: {route!r}")


def check_package(package):
    name = package.removesuffix("-dev")
    if not name.isidentifier() or name.startswith("_") or not safe_name(package):
        raise ValueError("expected a Python package name or a single .py file")


def snapshot_local(source, package, runtime):
    """Freeze a standalone file or the exact committed tree, never the working tree."""
    check_package(package)
    runtime.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=runtime, delete=False) as stream:
        pending = Path(stream.name)
    try:
        if source.is_file() and source.suffix == ".py":
            with ZipFile(pending, "w") as out:
                out.writestr(zip_entry(package + ".py"), source.read_bytes())
        elif source.is_dir() and (source / ".git").exists():
            commit = subprocess.check_output(
                git(source, "rev-parse", "--verify", "HEAD^{commit}"), text=True
            ).strip()
            write_snapshot(source, {"package": package, "commit": commit}, pending)
        else:
            raise ValueError("expected a .py file or the root of a local Git checkout")
        sha = file_digest(pending)
        target = runtime / f"{package}-{sha}.zip"
        if not target.exists() or file_digest(target) != sha:
            pending.replace(target)
        return sha
    finally:
        pending.unlink(missing_ok=True)


def prepare_plugin(
    local,
    source,
    route,
    *,
    requirements=DEFAULT_REQUIREMENTS,
    package=None,
    public=False,
):
    check_route(route)
    source = source.resolve(strict=True)
    package = package or (source.stem if source.is_file() else source.name)
    check_package(package)
    directory = local / "plugins" / route
    directory.mkdir(parents=True, exist_ok=True)
    inputs = requirements.read_bytes()
    # The environment installer uses --no-deps. Do not accept includes, editable
    # paths or pip options whose contents would escape the recorded lock.
    lines = inputs.decode("utf-8").splitlines()
    if not lines or not all(
        re.fullmatch(r"[\w.-]+==[\w.+!-]+", line) for line in lines
    ):
        raise ValueError("expected a complete lock with one name==version per line")
    sha = snapshot_local(source, package, local / "runtime")
    exe = prepare_environment(directory, requirements, worker=True)
    _, env = selected(directory, inputs)
    record = {
        "package": package,
        "module_id": route,
        "snapshot_sha256": sha,
        "public": public,
        "environment": env,
        "requirements": inputs.decode(),
    }
    # Publish the source and interpreter binding together, even after upgrades.
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
        pending = Path(stream.name)
        stream.write(json.dumps(record, indent=2).encode())
    try:
        pending.replace(directory / "plugin.json")
    finally:
        pending.unlink(missing_ok=True)
    return exe


def local_lock(local, route):
    check_route(route)
    directory = local / "plugins" / route
    record = json.loads((directory / "plugin.json").read_bytes())
    check_package(record["package"])
    sha = record["snapshot_sha256"]
    if (
        record["module_id"] != route
        or type(record["public"]) is not bool
        or not re.fullmatch(r"[0-9a-f]{64}", sha)
    ):
        raise ValueError("invalid local plugin binding")
    return dict(record, prefix="", local_plugin=True)


def local_binding(local, spec):
    directory = local / "plugins" / spec["module_id"]
    exe, _ = selected(
        directory, spec["requirements"].encode(), record=spec["environment"]
    )
    snapshot = local / "runtime" / f"{spec['package']}-{spec['snapshot_sha256']}.zip"
    if file_digest(snapshot) != spec["snapshot_sha256"]:
        raise ValueError("changed local plugin snapshot")
    return exe, snapshot, directory / spec["package"] / "data"


def local_module(spec, index, version):
    route = spec["module_id"]
    capabilities, commands = [], []
    operations = [("direct", "owner", "私聊执行原插件指令")]
    if spec["public"]:
        operations.append(("query", "public", "公开执行原插件指令"))
    for operation, audience, help_text in operations:
        capabilities.append(
            {
                "capability_id": operation,
                "effect": "write",
                "privacy_floor": audience,
                "invocation_policy": "command_only",
                "input_schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["text"],
                    "properties": {
                        "text": {"type": "string", "minLength": 1, "maxLength": 2048}
                    },
                },
            }
        )
        commands.append(
            {
                "operation_path": operation,
                "capability_id": operation,
                "parameter_mapping": {},
                "parameter_mode": "raw_tail",
                "raw_tail_parameter": "text",
                "help_text": help_text,
            }
        )
    return {
        "module_id": route,
        "route": route,
        "category": "platform",
        "factory_entry": f"sayu.module:Plugin{index}Factory",
        "module_version": version,
        "display": {"default_name": spec["package"]},
        "capabilities": capabilities,
        "commands": commands,
        "sources": [],
    }


def select_profiles(local, manifest, *, profiles=(), plugins=()):
    """An explicit selection never implicitly adds a sample or a source grant."""
    samples = sample_locks()
    bundled = {row["module_id"]: row for row in manifest["modules"]}
    if not profiles and not plugins:
        raise ValueError("select at least one plugin or bundled profile")
    if len(set(profiles) | set(plugins)) != len(profiles) + len(plugins):
        raise ValueError("duplicate plugin selection")
    locks = {key: samples[key] for key in profiles}
    modules = [bundled[lock["module_id"]] for lock in locks.values()]
    for index, route in enumerate(plugins):
        spec = local_lock(local, route)
        locks[route] = spec
        modules.append(local_module(spec, index, manifest["package_version"]))
    order = [row["module_id"] for row in modules]
    if len(set(order)) != len(order):
        raise ValueError("duplicate module ID")
    return locks, dict(manifest, modules=modules, module_order=order)


def registry(locks, manifest):
    modules = {row["module_id"]: row for row in manifest["modules"]}
    definitions = {}
    for key, spec in locks.items():
        module = modules[spec["module_id"]]
        path, symbol = module["factory_entry"].split(":")
        if path != "sayu.module":
            raise ValueError("invalid module factory namespace")
        definitions[key] = (
            symbol,
            {
                cap["capability_id"]: cap["privacy_floor"]
                for cap in module["capabilities"]
            },
        )
    return definitions
