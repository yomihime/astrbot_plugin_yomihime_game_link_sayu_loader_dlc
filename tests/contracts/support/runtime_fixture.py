"""Test message phases, identity, host registry and private worker bindings."""

import ast
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
MODULE = ROOT / "packages/sayu_loader/sayu/module.py"


PHASES = [
    [
        "cpinspect payload",
        "cporder",
        "cpstate",
        "cpfail",
        "cpnomatch",
        "cpstate",
        "cpadmin",
        "cpgroup",
        "cpgroup",
        "cpdirect",
        "cpdirect",
        "cpadmin",
    ],
    ["cpstate", "state"],
]


def event_for(phase, number):
    direct = phase == 0 and number in (9, 10)
    actor = "actor"
    if phase == 0 and 8 <= number <= 11:
        actor = "actor2"
    if phase == 0 and number == 12:
        actor = "owner"
    return {
        "actor_id": actor,
        "group_id": "" if direct else "room",
        "adapter_id": "astrbot",
        "conversation_kind": "direct" if direct else "group",
        "message_id": f"m{number}",
    }


def command_scope(sdk, view, *, http=None):
    """Supply the same message identity to private and public command probes."""
    async def command_input():
        return sdk.CommandInput(message_ref=view.invocation_id)

    return SimpleNamespace(
        invocation=view,
        message=SimpleNamespace(command_input=command_input),
        http=SimpleNamespace() if http is None else http,
    )


def worker_bindings(archive):
    """Read only the unique WORKERS declaration, independent of manifest field order."""
    module = ast.parse(archive.read("packages/sayu_loader/sayu/runtime.py"))
    declarations = [
        stmt.value
        for stmt in module.body
        if isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
        and stmt.targets[0].id == "WORKERS"
    ]
    if len(declarations) != 1:
        raise ValueError("expected exactly one WORKERS declaration")
    bindings = ast.literal_eval(declarations[0])
    if not isinstance(bindings, dict):
        raise ValueError("WORKERS must be a dictionary")
    return bindings


def sample_plugins():
    with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
        from sayu_build.plugin_profiles import registry, sample_locks

    manifest = json.loads(
        (ROOT / "packages/sayu_loader/yomihime.manifest.json").read_bytes()
    )
    return registry(sample_locks(), manifest)


def adapter(binding):
    # Import the production adapter with only the SDK symbols resolved at import.
    package = ModuleType("recovery_fixture")
    sdk = package._api_v2 = ModuleType("recovery_fixture._api_v2")
    sdk.ServiceUnavailable = type("Unavailable", (RuntimeError,), {})
    sdk.AccessDenied = type("AccessDenied", (RuntimeError,), {})
    sdk.InvalidInvocation = type("InvalidInvocation", (RuntimeError,), {})
    sdk.HttpRequest = lambda source, path, **fields: SimpleNamespace(
        source_id=source, path=path, **fields
    )
    sdk.SourceHttpError = type("SourceHttpError", (RuntimeError,), {})
    sdk.Privacy = SimpleNamespace(PRIVATE="private", PUBLIC="public")
    sdk.ErrorCode = SimpleNamespace(NOT_FOUND=1, UNSUPPORTED=2, UPSTREAM_ERROR=3)
    sdk.ModuleHandlers = lambda capabilities, *_: SimpleNamespace(
        capabilities=capabilities
    )
    runtime = ModuleType("recovery_fixture.sayu.runtime")
    runtime.WORKERS = {"probe": binding}
    runtime.PLUGINS = sample_plugins()
    runtime.PLUGINS["probe"] = ("ProbeFactory", {"query": "public", "account": "owner"})
    spec = importlib.util.spec_from_file_location(
        "recovery_fixture.sayu.module", MODULE
    )
    subpackage = ModuleType("recovery_fixture.sayu")
    subpackage.__path__ = [str(MODULE.parent)]
    target = importlib.util.module_from_spec(spec)
    with patch.dict(
        sys.modules,
        {
            package.__name__: package,
            subpackage.__name__: subpackage,
            runtime.__name__: runtime,
        },
    ):
        spec.loader.exec_module(target)
    return target
