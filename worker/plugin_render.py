"""Scope HTML rendering to one plugin generation and its readable files."""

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
        from gsuid_core.utils.fonts.fonts import FONT_ORIGIN_PATH

        check()
        path = Path(value).absolute()
        if ".." in path.parts:
            raise Unsupported("renderer input outside this plugin")
        if path == FONT_ORIGIN_PATH or path.is_relative_to(source) or path.is_relative_to(resources):
            if path.resolve() == path and (not path.exists() or path.stat().st_nlink == 1):
                return path
        raise Unsupported("renderer input outside this plugin")

    scope.check = check
    scope.file = checked_file
