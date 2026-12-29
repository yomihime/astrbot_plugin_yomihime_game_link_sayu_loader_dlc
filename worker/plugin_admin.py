"""Keep admin model and page declarations local to their worker generation."""

from importlib import import_module
import json
import os
from pathlib import Path
import sys
from weakref import ref

from port_errors import Unsupported


def install_admin(package, source, plugin, lifetime):
    from gsuid_core import data_store
    from plugin_web_images import ResourceImages
    from service_settings import _active_profile as profile

    plugin_root = (Path(source) / plugin).resolve()
    owner_name = profile.name if profile is not None else plugin
    single_file = None
    if profile is not None and profile.storage_name == plugin + ".py":
        single_file = (Path(source) / profile.storage_name).absolute()
    prefs = Path(data_store.PLUGIN_PREFS_PATH).absolute()
    resources = Path(data_store.RES).absolute()
    dist = (Path(data_store.DIST_PATH).absolute(), Path(data_store.DIST_EX_PATH).absolute())
    name = "gsuid_core.webconsole"
    webconsole = package(name, Path(__file__).parent / "webconsole_api")
    for submodule in tuple(sys.modules):
        if submodule.startswith(name + "."):
            del sys.modules[submodule]

    def check():
        if lifetime.retired or sys.modules.get(name) is not webconsole:
            raise Unsupported("admin registry belongs to a stopped generation")

    def get_caller_plugin_name():
        check()
        try:
            caller = Path(sys._getframe(2).f_code.co_filename).resolve()
        except ValueError:
            return None
        if single_file is not None:
            return owner_name if caller == single_file else None
        return plugin if caller.is_relative_to(plugin_root) else None

    async def setup_frontend_b():
        check()
        raise Unsupported("mounting the WebConsole requires a host administration service")

    def page_owner(owner):
        check()
        if owner and owner.strip("_").lower() not in (plugin.strip("_").lower(), owner_name.strip("_").lower()):
            raise Unsupported("WebConsole pages belong to this plugin only")

    def manage_pages():
        check()
        if profile is None:
            raise Unsupported("WebConsole registration requires a managed profile")
        profile._authorize()

    def private_path(value, roots):
        check()
        path = Path(os.path.abspath(value))
        if (not any(path.is_relative_to(base) for base in roots) or path.resolve() != path
                or (path.is_file() and path.stat().st_nlink != 1)):
            raise Unsupported("WebConsole files must belong to this profile")
        return path

    def page_path(value):
        if single_file is not None:
            raise Unsupported("a single-file plugin has no private static directory")
        return private_path(value, (plugin_root,))

    def catalog_directory(owner, value):
        page_owner(owner)
        manage_pages()
        path = Path(value).absolute()
        if (single_file is not None or path == plugin_root or not path.is_relative_to(plugin_root)
                or ".." in path.parts or any(":" in part for part in path.parts[1:])):
            return None
        path = page_path(path)
        return path if path.is_dir() else None

    # PluginPageSpec is a mutable dataclass. Preserve the checked directory
    # and index instead of treating a later assignment as a new registration.
    pages = {}

    def registered(spec):
        pages[spec.plugin_id, spec.page_id] = (ref(spec), page_path(spec.static_dir), spec.index)
        return spec

    def current_page(spec):
        check()
        entry = pages.get((spec.plugin_id, spec.page_id))
        if not entry or entry[0]() is not spec or entry[1:] != (spec.static_dir, spec.index):
            return False
        return webconsole.plugin_page.get_plugin_page(spec.plugin_id, spec.page_id) is spec

    def release_pages():
        for key in tuple(pages):
            if webconsole.plugin_page.get_plugin_page(*key) is None:
                del pages[key]

    def page_root(value, *, nested=False):
        root = page_path(value)
        for pointer, directory, _ in pages.values():
            spec = pointer()
            if spec is not None and current_page(spec) and (
                root == directory or (nested and root.is_relative_to(directory))
            ):
                return root
        raise Unsupported("static routers require this plugin's registered page directory")

    def static_path(value):
        path = Path(os.path.abspath(value))
        # The Hub SDK resolver also checks version.json alongside the script.
        if path.parent in dist and path.name in {
            "version.json", "gshub-plugin.js", "gshub-plugin.js.br", "gshub-plugin.js.gz"
        }:
            return private_path(path, dist)
        return page_path(path)

    def config_image(value):
        check()
        try:
            roots = (resources,) if single_file is not None else (plugin_root, resources)
            return private_path(value, roots).is_file()
        except Unsupported:
            return False

    def plugin_icon(owner):
        page_owner(owner)
        if single_file is not None:
            return None
        return page_path(plugin_root / "ICON.png")

    def prefs_path():
        manage_pages()
        return profile._private(prefs)

    def save_prefs(doc):
        # Use the same checked, atomic write as the private service settings.
        path = prefs_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        profile._replace_file(path, json.dumps(doc, ensure_ascii=False, indent=2).encode())

    def configs(owner):
        from gsuid_core.utils.plugins_config.gs_config import all_config_list

        manage_pages()
        page_owner(owner)
        # The native config-name fallback must never match a framework group.
        return {key: obj for key, obj in all_config_list.items() if obj.plugin_name == plugin}

    def require_auth():
        # A plugin's in-process ASGI application has no host login service.
        from fastapi import HTTPException

        check()
        raise HTTPException(status_code=401, detail="WebConsole session authentication is unavailable")

    webconsole._check = check
    webconsole._images = ResourceImages(resources, data_store.image_res, check, manage_pages)
    lifetime._close_web_images = webconsole._images.close
    webconsole._page_owner = page_owner
    webconsole._page_path = page_path
    webconsole._catalog_directory = catalog_directory
    webconsole._registered = registered
    webconsole._current_page = current_page
    webconsole._release_pages = release_pages
    webconsole._page_root = page_root
    webconsole._static_path = static_path
    webconsole._config_image = config_image
    webconsole._plugin_icon = plugin_icon
    webconsole._prefs_path = prefs_path
    webconsole._save_prefs = save_prefs
    webconsole._configs = configs
    webconsole._manage_pages = manage_pages
    webconsole._require_auth = require_auth
    webconsole.get_caller_plugin_name = get_caller_plugin_name
    module = import_module(name + ".mount_app")
    frontend = package(name + ".setup_frontend")
    frontend.DIST_PATH, frontend.DIST_EX_PATH = dist
    frontend.setup_frontend_b = webconsole.setup_frontend_b = setup_frontend_b
    webconsole.PageSchema = module.PageSchema
    webconsole.GsAdminModel = module.GsAdminModel
    webconsole.site = module.site
    webconsole.__all__ = ["PageSchema", "GsAdminModel", "site", "setup_frontend_b"]
    from gsuid_core.utils.plugins_config import button_action

    button_action._bind_web()
