"""Private data boundaries for local command policy and command receipt tools."""

import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import tempfile

from port_errors import Unsupported


def require_actor(ev):
    from plugin_ai.store import owner

    current = owner()
    if not ev or (ev.bot_id, ev.user_id) != (current.adapter, current.actor):
        raise Unsupported("command requires the current caller")


def require_audit(operator_user_id, bot_id):
    from plugin_ai.store import owner

    current = owner(write=True)
    if operator_user_id != current.actor or bot_id != current.adapter:
        raise Unsupported("command audit belongs to a different caller")


def private_path(path):
    from gsuid_core.ai_core import skill_files
    from gsuid_core.ai_core.resource import FILE_PATH

    value = Path(path)
    if not value.is_absolute():
        value = FILE_PATH / value
    return skill_files._path(value, root=FILE_PATH)


def forced_workspace(path):
    from gsuid_core.ai_core.planning.runtime import get_plan_context
    from plugin_ai.planning import workspace
    from plugin_ai.store import owner

    owner(write=True)
    context = get_plan_context()
    approved = workspace(context.root_task_id or context.task_id, context.task_id)
    if approved != path:
        raise Unsupported("unverified command workspace")
    return approved


def path_escapes(argument, sandbox):
    """Classify paths without resolving or probing anything outside the sandbox."""
    if "\0" in argument:
        return True
    candidate = Path(argument)
    target = candidate if candidate.is_absolute() else sandbox / candidate
    target = Path(os.path.normpath(target))
    if not target.is_relative_to(sandbox):
        return True
    try:
        private_path(target)
    except Unsupported:
        return True
    return False


def recall_path(*, write=False):
    from gsuid_core.ai_core import skill_files
    from gsuid_core.data_store import AI_CORE_PATH
    from plugin_ai.planning import partition_key
    from plugin_ai.store import owner

    owner(write=write)
    name = hashlib.sha256(json.dumps(partition_key(), separators=(",", ":")).encode()).hexdigest()
    return skill_files._path(AI_CORE_PATH / "command_aside" / (name + ".json"), root=AI_CORE_PATH)


def save_recall(data):
    target = recall_path(write=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False)
    pending = Path(handle.name)
    try:
        with handle:
            handle.write(data)
        os.replace(pending, target)
    finally:
        pending.unlink(missing_ok=True)


def source_root(root):
    from gsuid_core.ai_core import skill_files
    from gsuid_core.ai_core.command_aside.plugin_read import path_excluded

    path = skill_files._path(root, root=skill_files.source)
    # A command may declare a nested package as its source. Apply exclusions
    # from the original plugin root before treating this directory as a root.
    relative = path.relative_to(skill_files.source)
    if path_excluded(tuple(part.casefold() for part in relative.parts)) or (path.exists() and not path.is_dir()):
        raise Unsupported("only the active plugin source is readable")
    return path


def source_file(root, relative):
    from gsuid_core.ai_core import skill_files
    from gsuid_core.ai_core.command_aside.plugin_read import _SUFFIXES, path_excluded

    root = source_root(root)
    raw = relative.strip().replace("\\", "/")
    rel = Path(raw)
    if (not raw or rel.anchor or PureWindowsPath(raw).anchor or "\0" in raw or ":" in raw
            or path_excluded(tuple(p.casefold() for p in rel.parts)) or rel.suffix.lower() not in _SUFFIXES):
        return None
    candidate = skill_files._path(root / rel, root=root)
    return candidate if candidate.is_file() else None


def source_anchor(filename):
    from gsuid_core.ai_core import skill_files

    path = Path(filename).absolute()
    root = skill_files.source
    if not path.is_relative_to(root):
        return None
    rel = path.relative_to(root).as_posix()
    return (root, rel) if source_file(root, rel) is not None else None


def source_paths(root, suffixes, max_files, max_bytes):
    from gsuid_core.ai_core import skill_files
    from gsuid_core.ai_core.command_aside.plugin_read import _SUFFIXES, _MAX_BYTES, path_excluded
    from gsuid_core.ai_core.command_aside.source_lookup import _MAX_FILES

    root = source_root(root)
    if not frozenset(suffixes) <= _SUFFIXES:
        raise Unsupported("only plugin source and documentation are readable")
    if max_files > _MAX_FILES or (max_bytes is not None and max_bytes > _MAX_BYTES):
        raise Unsupported("plugin source request exceeds the receipt scan limit")
    items = []
    pending = [root] if root.is_dir() else []
    while pending and len(items) < max_files:
        directories = []
        for path in pending.pop().iterdir():
            if len(items) >= max_files:
                break
            rel = path.relative_to(root)
            if path_excluded(tuple(p.casefold() for p in rel.parts)):
                continue
            skill_files._path(path, root=root)
            if path.is_dir():
                directories.append(path)
            elif path.is_file() and path.suffix.lower() in suffixes:
                if max_bytes is None or path.stat().st_size <= max_bytes:
                    items.append((rel.as_posix(), path))
        pending.extend(reversed(directories))
    return items
