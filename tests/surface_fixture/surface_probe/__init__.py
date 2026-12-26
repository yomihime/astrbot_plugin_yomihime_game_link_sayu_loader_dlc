"""Check static declarations, then resolve requested public names in a disposable worker."""

import importlib
import inspect
import json
from pathlib import Path

from gsuid_core.data_store import get_res_path
from gsuid_core.server import on_core_start


def member_status(module, path):
    value = module
    parts = path.split(".")
    for index, name in enumerate(parts):
        try:
            value = inspect.getattr_static(value, name)
        except AttributeError:
            if (
                index == len(parts) - 1
                and isinstance(value, type)
                and any(
                    name in vars(base).get("__annotations__", {})
                    for base in value.__mro__
                )
            ):
                return "field_declared"
            if inspect.getattr_static(value, "__getattr__", None) is not None:
                return "dynamic_lookup_unchecked"
            return "no_static_export"
    return "exported"


@on_core_start
async def inspect_surface():
    request = json.loads(Path(__file__).with_name("declarations.json").read_bytes())
    imports = set(request["imports"])
    observations = {}
    pending = []
    for name, members in request["modules"].items():
        try:
            module = importlib.import_module(name)
        except ModuleNotFoundError as exc:
            missing = exc.name and (name == exc.name or name.startswith(exc.name + "."))
            observations[name] = {
                "module": "missing_module" if missing else "missing_dependency"
            }
        except Exception as exc:
            observations[name] = {
                "module": "import_error",
                "error_type": type(exc).__name__,
            }
        else:
            statuses = {member: member_status(module, member) for member in members}
            observations[name] = {
                "module": "imported",
                "members": statuses,
                "dynamic": {},
            }
            for member, state in statuses.items():
                if state == "dynamic_lookup_unchecked" and f"{name}.{member}" in imports:
                    pending.append((name, module, member))
    # Lazy resolution can populate module globals, so finish the entire static
    # pass first. Attribute availability does not establish callable behavior.
    for name, module, member in pending:
        try:
            # Resolve the public module alias, never a nested descriptor or
            # property. Checking a field must not execute plugin code.
            head, _, tail = member.partition(".")
            value = getattr(module, head)
        except AttributeError:
            result = {"status": "missing"}
        except Exception as exc:
            result = {"status": "error", "error_type": type(exc).__name__}
        else:
            if tail:
                state = member_status(value, tail)
                result = {"status": "resolved" if state in ("field_declared", "exported") else state}
            else:
                result = {"status": "none" if value is None else "resolved", "callable": callable(value)}
        observations[name]["dynamic"][member] = result
    output = get_res_path("surface_probe") / "observations.json"
    output.write_text(json.dumps(observations), encoding="utf8")
