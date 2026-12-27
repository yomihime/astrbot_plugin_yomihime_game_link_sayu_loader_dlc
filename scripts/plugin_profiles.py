"""Prepare immutable local plugins and derive their YGL command declarations."""

import json
import re
import subprocess
import tempfile
from pathlib import Path
from zipfile import ZipFile

from environments import prepare_environment, require_plugin_sdk, selected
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
    account=False,
):
    check_route(route)
    if type(account) is not bool or type(public) is not bool:
        raise ValueError("plugin permissions must be explicit booleans")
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
    require_plugin_sdk(inputs)
    sha = snapshot_local(source, package, local / "runtime")
    exe = prepare_environment(directory, requirements, worker=True)
    _, env = selected(directory, inputs)
    record = {
        "package": package,
        "module_id": route,
        "snapshot_sha256": sha,
        "public": public,
        "account": account,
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
        or type(record.get("account", False)) is not bool
        or record.keys() & {
            "player_policies", "player_api", "role_session_writeback", "mcp_vault", "local_ai_tools", "service_exports"
        }
        or not re.fullmatch(r"[0-9a-f]{64}", sha)
    ):
        raise ValueError("invalid local plugin binding")
    return dict(record, prefix="", local_plugin=True)


def local_binding(local, spec):
    directory = local / "plugins" / spec["module_id"]
    inputs = spec["requirements"].encode()
    require_plugin_sdk(inputs)
    exe, _ = selected(directory, inputs, record=spec["environment"])
    snapshot = local / "runtime" / f"{spec['package']}-{spec['snapshot_sha256']}.zip"
    if file_digest(snapshot) != spec["snapshot_sha256"]:
        raise ValueError("changed local plugin snapshot")
    return exe, snapshot, directory / spec["package"] / "data"


def local_module(spec, index, version):
    route = spec["module_id"]
    capabilities, commands = [], []
    operations = [("direct", "owner", "私聊执行原插件指令")]
    if spec.get("account") is True:
        operations.append(("account", "owner", "私聊执行本插件的个人账号指令"))
    if spec["public"]:
        operations.append(("query", "public", "公开执行原插件指令"))
    _declare_commands(capabilities, commands, operations)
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


def _declare_commands(capabilities, commands, operations):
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


def enable_notifications(manifest, selected):
    """Opt in to consent commands. No destination or transport is granted here."""
    if len(set(selected)) != len(selected) or set(selected) - set(manifest["module_order"]):
        raise ValueError("notifications must name distinct selected module IDs")
    for module in manifest["modules"]:
        if module["module_id"] not in selected:
            continue
        capabilities = module["capabilities"]
        audience = {cap["capability_id"]: cap["privacy_floor"] for cap in capabilities}
        if audience.get("direct") != "owner" or {"notify", "notify_group"} & audience.keys():
            raise ValueError("unexpected notification command declarations")
        operations = [("notify", "owner", "私聊通知授权 on / off / status")]
        if audience.get("query") == "public":
            operations.append(("notify_group", "public", "本群管理员通知授权 on / off / status"))
        _declare_commands(capabilities, module["commands"], operations)


def _account_capability(module):
    for capability in module["capabilities"]:
        if (
            capability["capability_id"] == "account"
            and capability["effect"] == "write"
            and capability["privacy_floor"] == "owner"
            and capability["invocation_policy"] == "command_only"
        ):
            return capability
    raise ValueError("account APIs require a private --account command")


def enable_local_ai_tools(locks, routes, *, offline):
    """Allow private tool registration without granting model or network access."""
    if routes and not offline:
        raise ValueError("local AI tools require an offline worker")
    if len(set(routes)) != len(routes):
        raise ValueError("duplicate local AI tools route")
    for route in routes:
        if not locks.get(route, {}).get("local_plugin"):
            raise ValueError("local AI tools require a selected local plugin")
        locks[route]["local_ai_tools"] = True


def enable_mcp_vaults(locks, manifest, routes):
    """Allow an operator-provisioned OS credential only on a private local command."""
    if len(set(routes)) != len(routes):
        raise ValueError("duplicate MCP vault")
    modules = {row["module_id"]: row for row in manifest["modules"]}
    for route in routes:
        if not locks.get(route, {}).get("local_plugin") or route not in modules:
            raise ValueError("MCP vaults require a selected local plugin")
        _account_capability(modules[route])
        locks[route]["mcp_vault"] = True


def enable_account_apis(locks, manifest, catalog, selections):
    """Declare fixed issuer policies without sharing a profile, data or grants."""
    modules = {row["module_id"]: row for row in manifest["modules"]}
    policies = {row["module_id"]: row for row in catalog["modules"]}
    families = {
        sample["player_api"]: sample["module_id"]
        for sample in sample_locks().values() if "player_api" in sample
    }
    selected = {}
    for binding in selections:
        route, _, family = binding.partition("=")
        if not locks.get(route, {}).get("local_plugin") or family not in families:
            raise ValueError("expected a selected local MODULE_ID=" + "|".join(sorted(families)))
        choices = selected.setdefault(route, set())
        if family in choices:
            raise ValueError("duplicate account API")
        choices.add(family)
    for route, choices in selected.items():
        module = modules[route]
        account = _account_capability(module)
        if module["sources"] or "required_sources" in account:
            raise ValueError("local module already has sources")
        names = tuple(families[name] for name in sorted(choices))
        sources = {}
        for name in names:
            policy = policies[name]
            declared = {item["source_id"]: item for item in policy["sources"]}
            for source in _account_capability(policy)["required_sources"]:
                item = declared[source]
                if item.get("authorization_only") is not True or item.get("max_redirects") != 0:
                    raise ValueError("expected fixed, authorization-only account sources")
                if sources.setdefault(source, dict(item)) != item:
                    raise ValueError("conflicting account source definitions")
        if not sources:
            raise ValueError("empty account API policy")
        module["sources"] = list(sources.values())
        account["required_sources"] = list(sources)
        locks[route]["player_policies"] = names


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
