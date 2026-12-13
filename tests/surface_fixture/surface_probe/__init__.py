"""Inspect plugin-visible names without invoking descriptors or dumping values."""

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
    expected = json.loads(Path(__file__).with_name("declarations.json").read_bytes())
    observations = {}
    for name, members in expected.items():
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
            observations[name] = {
                "module": "imported",
                "members": {
                    member: member_status(module, member) for member in members
                },
            }
    output = get_res_path("surface_probe") / "observations.json"
    output.write_text(json.dumps(observations), encoding="utf8")
