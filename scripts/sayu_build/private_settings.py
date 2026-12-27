"""Expose the worker's private presentation settings and in-process service edits."""

import ast

SERVICE_EDITS = {
    "update_plugin_service_config", "update_plugin_service_field", "update_sv_config", "update_sv_field",
}
PLUGIN_GROUPS = {"get_plugin_detail", "update_plugin_config", "update_plugin_config_item"}
SETTINGS = SERVICE_EDITS | PLUGIN_GROUPS | {
    "get_framework_config_list", "get_framework_config_detail", "update_framework_config",
    "update_framework_config_item", "_validate_git_mirror_config_write", "toggle_plugin",
}


def settings_helpers():
    return ast.parse("""
from copy import deepcopy as _copy
from gsuid_core.i18n import t
from gsuid_core.data_store import CONFIGS_PATH as _config_root
from gsuid_core.utils.plugins_config import gs_config as _settings
from sayu_api.services import current_plugin_settings as _current_plugin

def _settings_access():
    _manage_pages()
    from gsuid_core.shutdown import shutdown_event
    if shutdown_event.is_set():
        raise Unsupported("settings generation has stopped")

def _plugin_groups(owner):
    _settings_access()
    if not owner:
        raise Unsupported("settings require a plugin owner")
    return {key: obj for key, obj in _configs(owner).items()
            if isinstance(key, str) and not key.casefold().startswith("gscore") and obj.config_name == key}

def _presentation_groups():
    _settings_access()
    # The native registry also contains deployment, authorization, provider
    # and storage groups. Only these local rendering defaults are managed here.
    groups = {}
    for key, attr in (
        ("GsCore发送图片", "send_pic_config"),
        ("GsCore图片生成", "pic_gen_config"),
        ("GsCore按钮和MD配置", "bm_config"),
    ):
        obj = getattr(_settings, attr)
        if (_settings.all_config_list.get(key) is obj and obj.config_name == key
                and obj.plugin_name is None and obj.CONFIG_PATH == _config_root / (attr + ".json")):
            groups[key] = obj
    return groups
""").body


def _service_edit(node):
    # Native in-process workers have no remote state patch to send. Keep the
    # real Plugins.set/SV.set calls, including profile ACL and persistence checks.
    remote, = (item for item in node.body if isinstance(item, ast.If)
               and any(isinstance(call, ast.Call) and getattr(call.func, "id", "") == "_safe_push_sv_state_patch"
                       for call in ast.walk(item)))
    node.body.remove(remote)
    guard = """
_settings_access()
_page_owner(plugin_name)
if not plugin_name:
    raise Unsupported("service edits require a plugin owner")
"""
    if node.name.startswith("update_sv_"):
        guard += """
if sv_name in SL.lst and SL.lst[sv_name].plugins is not _current_plugin():
    raise Unsupported("service belongs to another declaration")
"""
    else:
        # The native fallback also tries a stripped UID suffix. An alias
        # cannot select a different declaration in the same plugin package.
        missing, = (item for item in node.body if isinstance(item, ast.If) and ast.unparse(item.test) == "not plugin")
        pos = node.body.index(missing) + 1
        node.body[pos:pos] = ast.parse("""
if plugin is not _current_plugin():
    raise Unsupported("plugin declaration does not own the active profile")
""").body
    node.body[1:1] = ast.parse(guard).body


def _plugin_method(node):
    node.body[1:1] = ast.parse("all_config_list = _plugin_groups(plugin_name)").body
    if node.name == "get_plugin_detail":
        return
    # Native matching accepts the plugin OR the config name. An explicit
    # group must never redirect a key to a different local group.
    group, = (item for item in ast.walk(node) if isinstance(item, ast.For)
              and ast.unparse(item.target) == "(cfg_key, config_obj)")
    group.body[:0] = ast.parse("""
if config_name and cfg_key.lower() != config_name.lower():
    continue
""").body


def settings_method(node):
    if node.name in PLUGIN_GROUPS:
        _plugin_method(node)
        return
    if node.name in SERVICE_EDITS:
        _service_edit(node)
        return
    # These are direct, managed Python calls. Preserve the Depends signatures
    # without publishing new administrative endpoints on the plugin's app.
    node.decorator_list.clear()
    if node.name == "toggle_plugin":
        # The pinned handler only returns a success message and changes no state.
        node.body[1:] = ast.parse("""
_settings_access()
_page_owner(plugin_name)
raise Unsupported("use update_plugin_service_field to change the local enabled setting")
""").body
        return
    if node.name == "_validate_git_mirror_config_write":
        # Keep the non-mirror path only. No URL validation or network access.
        node.body[2:] = ast.parse('raise Unsupported("Git mirror management is unavailable")').body
        return

    guard = "all_config_list = _presentation_groups()"
    if node.name == "get_framework_config_list":
        guard += "\nif isinstance(prefix, _Query): prefix = prefix.default"
    elif node.name == "get_framework_config_detail":
        # Nested option lists and mutable values must not escape the grant.
        node.body[-1].value = ast.Call(ast.Name("_copy", ast.Load()), [node.body[-1].value], [])
    else:
        guard += "\ndata = _copy(data)" if node.name == "update_framework_config" else "\nvalue = _copy(value)"
        for handler in ast.walk(node):
            if isinstance(handler, ast.ExceptHandler) and getattr(handler.type, "id", "") == "Exception":
                handler.body[:0] = ast.parse("if isinstance(e, Unsupported): raise").body
    node.body[1:1] = ast.parse(guard).body
