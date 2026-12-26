"""Validate explicit, per-module media permissions before building any worker."""

import json
from pathlib import Path
import runpy


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate key in upload policy")
    return result


def upload_policy(path, modules, *, offline, public_resources_only):
    if path is None:
        return {}
    if offline or public_resources_only:
        raise ValueError("upload permissions require an online worker")
    entries = json.loads(Path(path).read_bytes(), object_pairs_hook=_unique)
    if not isinstance(entries, dict) or not entries or entries.keys() - set(modules):
        raise ValueError("upload policy must name only selected module IDs")
    # Use exactly the parser shipped in the worker. It has no import-time
    # dependency on the operator's optional client libraries or plugin data.
    transport = Path(__file__).resolve().parents[1] / "worker/plugin_upload_transport.py"
    validate = runpy.run_path(str(transport))["validate_grants"]
    for grants in entries.values():
        if not validate(grants):
            raise ValueError("empty upload permission set")
    return entries
