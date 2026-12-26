"""Public import paths shared by the command, message and persistence APIs.

Each alias points to the original object of this worker generation. Resolve
only explicitly listed exports after both sides of the import are installed.
"""

from importlib import import_module
from io import BytesIO
from pathlib import Path
import sys

from PIL import Image, ImageDraw, ImageFilter, ImageFont


def _module(name):
    return sys.modules["gsuid_core." + name]


def bind_imports(namespace):
    """Resolve native from-imports against this generation's translated modules."""
    from .imports import IMPORTS

    name = namespace["__name__"]
    if namespace.get("_sayu_imports_bound"):
        return
    namespace["_sayu_imports_bound"] = True
    links = {}
    for alias, (source, member) in IMPORTS[name].items():
        if alias in namespace:
            continue
        module = sys.modules.get(source)
        if module is not None and (member is None or member in vars(module)):
            namespace[alias] = module if member is None else vars(module)[member]
        else:
            links[alias] = (source, member)
    if not links:
        return
    previous = namespace.get("__getattr__")
    listing = namespace.get("__dir__")

    def resolve(key):
        if key not in links:
            if previous is not None:
                return previous(key)
            raise AttributeError(f"module {name!r} has no attribute {key!r}")
        if name not in sys.modules or vars(sys.modules[name]) is not namespace:
            raise AttributeError(f"module {name!r} has been retired")
        source, member = links[key]
        module = import_module(source)
        value = module if member is None else getattr(module, member)
        namespace[key] = value
        return value

    def directory():
        return sorted(set(listing() if listing is not None else namespace) | links.keys())

    namespace.update(__getattr__=resolve, __dir__=directory)


def _publish(source, names, *targets):
    module = _module(source)
    for name in names.split():
        value = getattr(module, name)
        for target in targets:
            setattr(_module(target), name, value)


def bind_messages():
    """Complete circular imports after service and image registration."""
    _publish("trigger", "Trigger", "sv")
    _publish("bot", "Bot", "trigger")
    _publish("models", "Event", "trigger", "utils.image.image_tools")
    _publish("models", "TaskContext format_node_preview normalize_node_items", "bot", "handler")
    _publish("models", "TraceContext NODE_MARK", "handler")
    _publish("models", "MessageSend", "gs_logger")
    _publish("models", "Message", "load_template")
    _publish("message_models", "Button ButtonType", "load_template")
    _publish("segment", "MessageSegment", "gs_logger")
    _publish("segment", "is_split_button check_same_buttons", "bot")
    _publish("load_template", "parse_button custom_buttons button_templates", "bot")
    _publish("data_store", "PLUGINS_CONFIGS_PATH", "config")
    _publish("data_store", "image_res", "segment")
    _publish("data_store", "get_res_path", "config", "load_template", "utils.image.image_tools", "utils.image.utils")
    _publish("utils.plugins_config.gs_config", "bm_config pic_gen_config", "segment")
    _publish("utils.plugins_config.gs_config", "pic_gen_config", "utils.image.convert")
    _publish("utils.plugins_config.gs_config", "log_config", "handler")
    _publish("utils.image.convert", "text2pic", "segment")
    common = (
        "sv", "bot", "handler", "load_template", "global_val", "utils.image.convert",
        "utils.image.utils", "utils.image.image_tools", "utils.download_resource.download_file",
    )
    _publish("i18n", "t", *common, "pool", "segment")
    _publish("logger", "logger", *common, "segment")
    _module("bot").i18n = _module("i18n")
    for target in ("segment", "utils.image.convert", "utils.image.image_tools"):
        module = _module(target)
        module.Image, module.BytesIO, module.Path = Image, BytesIO, Path
    for target in ("utils.image.convert", "utils.image.image_tools"):
        module = _module(target)
        module.ImageDraw, module.ImageFont = ImageDraw, ImageFont
    _module("utils.image.image_tools").ImageFilter = ImageFilter


def bind_runtime():
    """Link lifecycle hooks and model types after the ORM and scheduler exist."""
    import sqlmodel

    _publish("global_val", "bot_traffic", "bot")
    _publish("utils.image.image_tools", "normalize_image_for_history", "bot", "handler")
    common = ("aps", "server", "meta_plugins", "utils.api.mys.base_request", "utils.api.mys.pass_request")
    _publish("i18n", "t", *common)
    _publish("logger", "logger", *common, "utils.database.base_models")
    _publish("logger", "hl_plugin", "server")
    _publish("gs_logger", "GsLogger", "server")
    _publish("config", "core_config", "aps", "server")
    _publish("config", "plugin_config_store", "server")
    _publish("aps", "remove_repeat_job", "gss")
    _publish("server", "on_core_shutdown", "pool", "handler")
    _publish("bot", "Bot", "utils.database.api", "utils.api.mys.base_request")
    _publish("bot", "call_bot", "utils.api.mys.base_request")
    _publish("models", "Event", "utils.database.api", "subscribe")
    _publish("models", "Message", "subscribe")
    _publish("segment", "MessageSegment", "subscribe")
    _publish("utils.database.models", "CoreUser CoreGroup Subscribe", "handler")
    _publish("utils.database.base_models", "Bind", "utils.database.api")
    _publish("utils.database.base_models", "DatabaseWriteTimeout", "global_val")
    _publish("utils.database.write_gate", "WriteGateTimeout", "global_val")
    _publish("data_store", "get_res_path", "utils.database.base_models")
    _publish("utils.plugins_config.gs_config", "database_config", "utils.database.base_models")
    _module("utils.database.api").is_wal = False
    models = _module("utils.database.base_models")
    models.i18n_t = _module("i18n").t
    for name in ("SQLModel", "Field", "col", "and_", "delete", "select", "update"):
        setattr(models, name, getattr(sqlmodel, name))
    from .imports import IMPORTS

    for name in IMPORTS.keys() & sys.modules.keys():
        bind_imports(vars(sys.modules[name]))
