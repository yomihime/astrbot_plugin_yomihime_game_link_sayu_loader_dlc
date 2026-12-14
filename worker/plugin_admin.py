"""Keep admin model and page declarations local to their worker generation."""

from importlib import import_module
from pathlib import Path
import sys

from port_errors import Unsupported


def install_admin(package, source, plugin, lifetime):
    plugin_root = (Path(source) / plugin).resolve()
    name = "gsuid_core.webconsole"
    webconsole = package(name, Path(__file__).parent / "webconsole_api")
    sys.modules.pop(name + ".mount_app", None)

    def check():
        if lifetime.retired or sys.modules.get(name) is not webconsole:
            raise Unsupported("admin registry belongs to a stopped generation")

    def get_caller_plugin_name():
        check()
        try:
            caller = Path(sys._getframe(2).f_code.co_filename).resolve()
        except ValueError:
            return None
        return plugin if caller.is_relative_to(plugin_root) else None

    async def setup_frontend_b():
        check()
        raise Unsupported("mounting the WebConsole requires a host administration service")

    webconsole._check = check
    webconsole.get_caller_plugin_name = get_caller_plugin_name
    module = import_module(name + ".mount_app")
    frontend = package(name + ".setup_frontend")
    frontend.setup_frontend_b = webconsole.setup_frontend_b = setup_frontend_b
    webconsole.PageSchema = module.PageSchema
    webconsole.GsAdminModel = module.GsAdminModel
    webconsole.site = module.site
    webconsole.__all__ = ["PageSchema", "GsAdminModel", "site", "setup_frontend_b"]
