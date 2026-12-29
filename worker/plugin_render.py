"""Scope HTML rendering to one plugin generation and its readable files."""

import asyncio
from pathlib import Path
import sys

from port_errors import Unsupported


def install_render(package, source, data, lifetime):
    scope = package("gsuid_core._render_scope")
    source = Path(source).resolve()
    resources = Path(data).resolve() / "resources"
    for name in tuple(sys.modules):
        if name == "gsuid_core.utils.html_render" or name.startswith("gsuid_core.utils.html_render."):
            del sys.modules[name]
    vars(sys.modules["gsuid_core.utils"]).pop("html_render", None)

    def check():
        if lifetime.retired or sys.modules.get(scope.__name__) is not scope:
            raise Unsupported("HTML renderer generation has stopped")

    def checked_file(value):
        check()
        path = Path(value)
        if ".." in path.parts or (path.anchor and not path.is_absolute()):
            raise Unsupported("renderer input outside this plugin")
        path = source / path
        if path.is_relative_to(source) or path.is_relative_to(resources):
            if path.resolve() == path and (not path.exists() or path.stat().st_nlink == 1):
                return path
        raise Unsupported("renderer input outside this plugin")

    def read_font(value):
        check()
        from plugin_help import asset_root, bundled_font

        path = Path(value)
        if path.parent == asset_root() / "fonts":
            return bundled_font(path)
        path = checked_file(path)
        if not path.is_file():
            raise FileNotFoundError(f"Font file not found: {path}")
        return path.read_bytes()

    async def run(operation, *args, **kwargs):
        def invoke():
            check()
            if isinstance(getattr(operation, "__self__", None), Path):
                checked_file(operation.__self__)
            return operation(*args, **kwargs)

        check()
        result = await asyncio.to_thread(invoke)
        check()
        return result

    scope.check = check
    scope.file = checked_file
    scope.read_font = read_font
    scope.run = run
