"""Directories for native AI files contain only one profile and caller."""

from hashlib import sha256
import json
from pathlib import Path, PureWindowsPath

from port_errors import Unsupported


class PrivateFolder:
    def __init__(self, root, area, grant):
        self.root = Path(root).absolute()
        key = grant.adapter, grant.actor
        name = sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()
        self.path = self.root / area / name

    def checked(self, path):
        path = Path(path)
        if not path.is_relative_to(self.path) or self.root.resolve() != self.root:
            raise Unsupported("path outside the private owner directory")
        cursor = self.root
        for part in path.relative_to(self.root).parts:
            if (part in (".", "..") or part.endswith((".", " ")) or any(ch in part for ch in ":\\/\0")
                    or PureWindowsPath(part).is_reserved()):
                raise Unsupported("unsafe private filename")
            cursor = cursor / part
            if cursor.is_symlink() or getattr(cursor, "is_junction", lambda: False)():
                raise Unsupported("private file links are unavailable")
            if cursor.exists() and not cursor.is_dir() and (
                cursor != path or not cursor.is_file() or cursor.stat().st_nlink != 1
            ):
                raise Unsupported("expected a private file")
        return cursor


def error_folder(*, write=False):
    from gsuid_core.data_store import get_res_path
    from plugin_ai.planning import partition_name
    from plugin_ai.store import owner

    grant = owner(write=write)
    if grant.account_records:
        raise Unsupported("error event history is not available during an account operation")
    area = Path("ai_statistics_error_events") / partition_name()
    return PrivateFolder(get_res_path(), area, grant)


def error_day(day):
    if not isinstance(day, str) or not day or any(c in day for c in "/\\:\0"):
        raise Unsupported("invalid error event day")
    scope = error_folder(write=True)
    return scope.checked(scope.path / f"{day}.jsonl")
