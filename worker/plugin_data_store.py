"""Profile-local paths exposed to plugins through gsuid_core.data_store."""

import sys
from pathlib import Path

from port_errors import Unsupported


DIRECTORIES = {
    "image_res": "IMAGE_TEMP",
    "data_cache_path": "DATA_CACHE_PATH",
    "CORE_STATUS_CACHE_DIR": "data_cache/core_status",
    "backup_path": "GsCore_BACKUP_PATH",
    "gscore_data_path": "GsCore",
    "error_mark_path": "logs/error_reports",
    "CONFIGS_PATH": "configs",
    "PLUGINS_CONFIGS_PATH": "plugins_configs",
    "THEME_CONFIGS_PATH": "themes",
    "LIVE_CHAT_DIR": "webconsole_live_chat",
    "BRAND_DIR": "brand",
    "AI_CORE_PATH": "ai_core",
}

PATHS = {
    "PLUGIN_STORE_INDEX_CACHE_PATH": "plugin_store_index.json",
    "THEME_CONFIG_PATH": "theme_config.json",
    "LOGS_CONFIG_PATH": "logs/configs/logs_config.json",
    "DIST_EX_PATH": "dist",
    "WEB_SESSIONS_PATH": "webconsole_sessions.json",
    "CHAT_PREFS_PATH": "webconsole_chat_prefs.json",
    "PLUGIN_PREFS_PATH": "webconsole_plugin_prefs.json",
    "GITHUB_AUTH_PATH": "webconsole_github.json",
    "GITHUB_STARS_CACHE_PATH": "webconsole_github_stars.json",
    "LIVE_CHAT_IDENTITY_PATH": "webconsole_live_chat/identity.json",
    "LIVE_CHAT_INDEX_PATH": "webconsole_live_chat/index.json",
    "LIVE_CHAT_CONVS_DIR": "webconsole_live_chat/conversations",
    "BRAND_CONFIG_PATH": "plugins_configs/brand.json",
    "BRAND_ICON_PATH": "brand/ICON.png",
}


def storage_lifetime():
    """Capture the installing worker even when an async cache miss suspends."""
    generation = sys.modules.get("gsuid_core.app_life")

    def check():
        if generation is not None and (
            generation.retired or sys.modules.get("gsuid_core.app_life") is not generation
        ):
            raise Unsupported("plugin storage generation has retired")

    return check


def install_data_store(module, data_root):
    """Keep a borrowed accessor tied to its original worker generation."""
    # The plugin registry and the data API must agree on the packaged library.
    # These are virtual zip paths, never the host's Core or frontend directories.
    module.core_path = Path(__file__).parent / "registry_api"
    module.WEBCONSOLE_PATH = module.core_path / "webconsole"
    module.DIST_PATH = module.WEBCONSOLE_PATH / "dist"
    sys.modules.pop("gsuid_core.day_jsonl_store", None)
    resources = data_root / "resources"
    check = storage_lifetime()

    def get_res_path(_path=None):
        check()
        if sys.modules.get(module.__name__) is not module:
            raise Unsupported("retired plugin resource accessor")
        name = _path
        root = resources
        if isinstance(name, Path):
            # Native Path arguments name a filesystem target directly. Anchor the
            # result now so a later cwd change cannot redirect this resource.
            root = Path(name).absolute()
        elif name is not None:
            parts = name if isinstance(name, (tuple, list)) else (name,)
            for part in parts:
                if (
                    not isinstance(part, str)
                    or Path(part).anchor
                    or ".." in Path(part).parts
                ):
                    raise ValueError("invalid resource directory")
                root /= part
        if not root.resolve().is_relative_to(resources):
            raise ValueError("resource directory outside plugin resources")
        # A plugin may reopen an existing file through this same public accessor.
        # Use the local filesystem here, without triggering a static resource fetch.
        if not Path(root).is_file():
            root.mkdir(exist_ok=True, parents=True)
        if getattr(sys.modules.get("game_profile"), "PUBLIC_RESOURCES_ONLY", False):
            from resource_demand import ResourcePath

            return ResourcePath(root)
        return root

    root = get_res_path()
    module.gs_data_path = module.RES = root
    module.get_res_path = get_res_path
    for key, directory in DIRECTORIES.items():
        setattr(module, key, get_res_path(directory))
    for key, relative in PATHS.items():
        setattr(module, key, root / relative)
    return get_res_path
