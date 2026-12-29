"""Private MCP catalogue files and node registration, independent of MCP transports."""

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps
from io import StringIO
from pathlib import Path, PureWindowsPath

from port_errors import Unsupported


_registering = ContextVar("registering_mcp_node", default=None)


def register_catalog_node(node):
    from gsuid_core.ai_core.agent_node import register_agent_node

    require_management()
    token = _registering.set(node)
    try:
        return register_agent_node(node)
    finally:
        _registering.reset(token)


def is_catalog_node(node):
    return node is _registering.get() and node.source == "mcp"


def require_management():
    from service_settings import _active_profile

    if _active_profile is None:
        raise Unsupported("MCP catalogue requires an active management scope")
    _active_profile._authorize()
    return _active_profile


class CatalogFiles:
    """Bind the native manager's file operations to a private, immutable root."""

    def __init__(self, root, check):
        from service_settings import _active_profile

        self.root = Path(root)
        self.profile = _active_profile
        self.check = check

    def path(self, name):
        self.check()
        if (self.profile is None or not isinstance(name, str) or not name.strip()
                or name in (".", "..") or name[-1] in " ."
                or any(c in name for c in '/\\:\0*?<>|"')
                or PureWindowsPath(name).is_reserved()):
            raise Unsupported("invalid private catalogue name")
        return self.profile._private(self.root / (name + ".json"))

    def _write(self, path):
        if require_management() is not self.profile or self.path(path.stem) != path:
            raise Unsupported("not a private catalogue file")

    @contextmanager
    def open(self, path, mode, *, encoding):
        if self.path(path.stem) != path or path.name != path.stem + ".json":
            raise Unsupported("invalid catalogue file")
        if mode == "r":
            with path.open("r", encoding=encoding) as stream:
                yield stream
            return
        if mode != "w":
            raise Unsupported("unsupported catalogue operation")
        self._write(path)
        with StringIO() as output:
            yield output
            self._write(path)
            self.profile._replace_file(path, output.getvalue().encode(encoding))

    def remove(self, path):
        self._write(path)
        path.unlink()

    def save_overlay(self, name, overlay):
        import json

        path = self.path(name)
        self._write(path)
        if not overlay:
            if path.exists():
                self.remove(path)
            return path
        self.root.mkdir(parents=True, exist_ok=True)
        with self.open(path, "w", encoding="utf-8") as stream:
            json.dump(dict(overlay), stream, ensure_ascii=False, indent=2)
        return path

    def delete_overlay(self, name):
        path = self.path(name)
        self._write(path)
        if not path.exists():
            return False
        self.remove(path)
        return True

    def guard(self, fn):
        @wraps(fn)
        def invoke(manager, *args, **kwargs):
            self.check()
            if fn.__name__ in ("create_config", "update_config", "delete_config", "reload"):
                if require_management() is not self.profile:
                    raise Unsupported("retired catalogue")
            elif fn.__name__ != "__init__":
                grant = self.profile._grant.get() if self.profile is not None else None
                if not grant or not grant.writable or grant.profile is not self.profile:
                    # Settings may include headers or environment variables. Do
                    # not hand an unprivileged command a live mutable object.
                    if any(c.env or c.headers for c in manager._cache.values()):
                        raise Unsupported("private server settings require management scope")
                    return deepcopy(fn(manager, *args, **kwargs))
            return fn(manager, *args, **kwargs)

        return invoke
