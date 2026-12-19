"""Keep admin model and page declarations local to their worker generation."""

from importlib import import_module
import os
from pathlib import Path
import sys

from port_errors import Unsupported


def install_admin(package, source, plugin, lifetime):
    from service_settings import _active_profile as profile

    plugin_root = (Path(source) / plugin).resolve()
    name = "gsuid_core.webconsole"
    webconsole = package(name, Path(__file__).parent / "webconsole_api")
    for submodule in ("mount_app", "app_app", "plugin_page"):
        sys.modules.pop(f"{name}.{submodule}", None)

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

    def page_owner(owner):
        check()
        if owner and owner.strip("_").lower() != plugin.lower():
            raise Unsupported("WebConsole pages belong to this plugin only")

    def manage_pages():
        check()
        if profile is None:
            raise Unsupported("WebConsole registration requires a managed profile")
        profile._authorize()

    def page_path(value):
        check()
        path = Path(os.path.abspath(value))
        if (not path.is_relative_to(plugin_root) or path.resolve() != path
                or (path.is_file() and path.stat().st_nlink != 1)):
            raise Unsupported("WebConsole files must belong to the plugin package")
        return path

    def require_auth():
        # A plugin's in-process ASGI application has no host login service.
        from fastapi import HTTPException

        check()
        raise HTTPException(status_code=401, detail="WebConsole session authentication is unavailable")

    webconsole._check = check
    webconsole._page_owner = page_owner
    webconsole._page_path = page_path
    webconsole._manage_pages = manage_pages
    webconsole._require_auth = require_auth
    webconsole.get_caller_plugin_name = get_caller_plugin_name
    module = import_module(name + ".mount_app")
    frontend = package(name + ".setup_frontend")
    frontend.setup_frontend_b = webconsole.setup_frontend_b = setup_frontend_b
    webconsole.PageSchema = module.PageSchema
    webconsole.GsAdminModel = module.GsAdminModel
    webconsole.site = module.site
    webconsole.__all__ = ["PageSchema", "GsAdminModel", "site", "setup_frontend_b"]
