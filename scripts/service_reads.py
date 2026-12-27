"""Declare explicit SDK meta-service reads as YGL capability dependencies."""

from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
import json


def _binding(text):
    caller, sep, rest = text.partition("=")
    parts = rest.split(":")
    if not sep or not caller or len(parts) != 3 or not all(
        name and len(name) <= 128 and name.isprintable() and name == name.strip()
        for name in parts
    ):
        raise ValueError("expected CALLER=PROVIDER:PLUGIN:SERVICE")
    return caller, *parts


def _private_direct(module):
    for cap in module["capabilities"]:
        if (cap["capability_id"] == "direct" and cap["privacy_floor"] == "owner"
                and cap["invocation_policy"] == "command_only"):
            return cap
    raise ValueError("service reads require a private direct command")


def declare_service_reads(locks, manifest, bindings):
    """The plugin's own registration is required at runtime on the provider.

    Restrict each grant to one local pair. The providers have no standalone
    command and no route to the caller's account or message ports.
    """
    modules = {module["module_id"]: module for module in manifest["modules"]}
    edges = {}
    graph = TopologicalSorter()
    seen = set()
    for text in bindings:
        caller, provider, plugin, service = _binding(text)
        if caller == provider or any(
            key not in modules or locks.get(key, {}).get("local_plugin") is not True
            for key in (caller, provider)
        ):
            raise ValueError("service reads require two distinct selected local routes")
        lookup = caller, plugin, service
        if lookup in seen:
            raise ValueError("ambiguous SDK service binding")
        seen.add(lookup)
        graph.add(caller, provider)
        key = (caller, provider, plugin, service)
        operation = "read_" + sha256(json.dumps(key).encode()).hexdigest()[:16]
        if operation in edges or any(
            d["capability_id"] == operation for d in modules[provider]["capabilities"]
        ):
            raise ValueError("duplicate service capability")
        _private_direct(modules[caller])
        edges[operation] = key

    # Each worker processes one request at a time. Opposing dependency
    # edges could otherwise leave two simultaneous callers waiting on one another.
    try:
        graph.prepare()
    except CycleError:
        raise ValueError("cyclic SDK service dependencies") from None

    for operation, (caller, provider, plugin, service) in edges.items():
        command = _private_direct(modules[caller])
        command.setdefault("required_capabilities", []).append({
            "module_id": f"sayu_loader/{provider}", "capability_id": operation,
        })
        modules[provider]["capabilities"].append({
            "capability_id": operation,
            "effect": "read_only",
            "privacy_floor": "owner",
            "invocation_policy": "command_only",
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"payload": {"type": "string", "minLength": 2, "maxLength": 8192}},
                "required": ["payload"],
            },
        })
        locks[provider].setdefault("service_exports", {})[operation] = (plugin, service)
    return edges
