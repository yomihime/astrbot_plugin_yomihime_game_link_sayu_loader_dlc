"""Assemble gsuid_core and preserve the worker's existing import surface."""

import sys
from pathlib import Path
from types import ModuleType

from sayu_api import exports, services
import plugin_text_image
from plugin_adapter_log import GsLogger
from plugin_ai import install_ai
from plugin_app_life import install_app_life
from sayu_api.bot import (
    Bot,
    BotReceiveMode,
    SessionWaiterProtocol,
    adapter_log_counts as adapter_log_counts,
    call_bot,
    reset_adapter_log,
)
from plugin_core_config import install_core_config
from plugin_data_store import install_data_store
from sayu_api.dispatch import (
    HANDLED_NO_OUTPUT as HANDLED_NO_OUTPUT,
    NoMatch as NoMatch,
    command_event as command_event,
    dispatch as dispatch,
    dispatch_event as dispatch_event,
)
from plugin_downloads import install_downloads
from plugin_help import install_help
from plugin_i18n import install_i18n
from plugin_image_fetch import install_image_fetch
from plugin_image_tools import install_image_tools
from plugin_logger import install_logger
from sayu_api import segments as media_api
from sayu_api.segments import (
    _image_bytes as _image_bytes,
    _media_bytes as _media_bytes,
    install_conversions,
    install_media_paths,
    process_buttons,
    worker_font as worker_font,
)
from plugin_messages import (
    NODE_MARK,
    NODE_MAX_DEPTH,
    NODE_MAX_MEDIA,
    Button,
    ButtonList,
    ButtonT,
    ButtonType,
    Event,
    HttpTraceContext,
    HttpTraceDetail,
    HttpTraceJsonlRecord,
    HttpTraceLife,
    HttpTraceListItem,
    HttpTraceLogLine,
    Message,
    MessageReceive,
    MessageSend,
    TaskContext,
    TraceContext,
    format_node_preview,
    normalize_node_items,
)
from plugin_minigg import install_minigg
from plugin_outbound import message_list_to_str, without_direct_at
from plugin_pool import install_pool
from plugin_public_api import API_VERSION, install_public_api
from plugin_public_http import PublishedImages
from plugin_qrlogin import install_qrlogin
from sayu_api.services import (
    SVList as SVList,
    active_account_routes as active_account_routes,
    flush_loaded_service_settings as flush_loaded_service_settings,
    get_plugin_available_prefix as get_plugin_available_prefix,
    modify_func as modify_func,
    plugin_settings as plugin_settings,
    private_service_registration as private_service_registration,
    registered_triggers as registered_triggers,
    registration_counts as registration_counts,
    registration_scope as registration_scope,
)
from plugin_settings import install_settings
from plugin_status import install_status
from port_errors import Unsupported
from service_settings import select_service_profile
from target_transport import UnsupportedMessage as UnsupportedMessage


MAX_INPUT_IMAGE_BYTES = 16 * 1024 * 1024
MAX_INPUT_PIXELS = 12_000_000


def get_res_path(_path=None):
    return sys.modules["gsuid_core.data_store"].get_res_path(_path)


def __getattr__(name):
    # Audit tools inspect the live lists, which change during scoped registration.
    if name in ("_routes", "_account_routes"):
        return getattr(services, name)
    if name in ("SV", "Plugins"):
        return getattr(sys.modules.get("gsuid_core.sv", services), name)
    if name in ("MessageSegment", "convert_img", "convert_img_sync"):
        module = "gsuid_core.segment" if name == "MessageSegment" else "gsuid_core.utils.image.convert"
        return getattr(sys.modules.get(module), name, getattr(media_api, name))
    raise AttributeError(name)


def package(name, directory=None):
    module = ModuleType(name)
    module.__path__ = [] if directory is None else [str(directory)]
    module.__package__ = name
    sys.modules[name] = module
    parent, _, child = name.rpartition(".")
    if parent and parent in sys.modules:
        setattr(sys.modules[parent], child, module)
    return module


def _install_message_api(source, data_root):
    messages = package("gsuid_core.message_models")
    messages.Button = Button
    messages.T = ButtonT
    messages.ButtonType = ButtonType
    messages.ButtonList = ButtonList
    messages.__all__ = ["Button", "ButtonList", "ButtonType", "T"]
    from msgspec import json as msgjson

    bot = package("gsuid_core.bot")
    package("gsuid_core.gs_logger").GsLogger = bot.GsLogger = GsLogger
    bot.Bot = Bot
    bot.BotReceiveMode = BotReceiveMode
    bot.SessionWaiterProtocol = SessionWaiterProtocol
    bot.message_list_to_str = message_list_to_str
    bot._without_direct_at = without_direct_at
    bot.call_bot = call_bot
    bot.msgjson = msgjson
    models = package("gsuid_core.models")
    models.Event = Event
    models.Message = Message
    models.MessageReceive = MessageReceive
    models.MessageSend = MessageSend
    for model in (
        TaskContext,
        TraceContext,
        HttpTraceContext,
        HttpTraceListItem,
        HttpTraceLogLine,
        HttpTraceDetail,
        HttpTraceJsonlRecord,
    ):
        model.__module__ = models.__name__
        setattr(models, model.__name__, model)
    models.HttpTraceLife = HttpTraceLife
    models.NODE_MARK = NODE_MARK
    models.NODE_MAX_DEPTH = NODE_MAX_DEPTH
    models.NODE_MAX_MEDIA = NODE_MAX_MEDIA
    models.normalize_node_items = normalize_node_items
    models.format_node_preview = format_node_preview
    segments = package("gsuid_core.segment")
    install_media_paths(segments, source, data_root)
    segments.process_buttons = process_buttons
    return bot, segments


def _install_handler(core, core_config):
    from plugin_inbound import decode_inbound_frame
    from sayu_api.dispatch import install_handler_checks

    handler = package("gsuid_core.handler")
    handler.IS_HANDDLE = True

    def set_handle(is_handle):
        from service_settings import _grant

        services._active_services(core.app_life)
        grant = _grant.get()
        if not grant or not grant.writable:
            raise Unsupported("dispatch control requires a private management grant")
        handler.IS_HANDDLE = is_handle

    handler.set_handle = set_handle
    handler.command_start = core_config.get_config("command_start")
    handler.enable_empty = core_config.get_config("enable_empty_start")
    handler._command_start = list(handler.command_start)
    if handler.command_start and handler.enable_empty:
        handler._command_start.append("")
    handler.decode_inbound_frame = decode_inbound_frame
    install_handler_checks(handler, core.app_life)
    return handler


def _install_images(plugin, source, data_root, segments):
    package("gsuid_core.utils.image")
    profile = sys.modules.get("game_profile")
    verified_urls = None
    if getattr(profile, "PUBLIC_RESOURCES_ONLY", False):
        # A restricted package without a matching manifest grants no URLs.
        verified_urls = (
            getattr(profile, "STATIC_RESOURCE_URLS", ())
            if getattr(profile, "PACKAGE", None) == plugin
            else ()
        )
    published = PublishedImages(source, plugin, verified_urls=verified_urls)
    segments._published_urls = frozenset(published.urls)
    segments.sget = install_image_fetch(package, data_root, published=published).sget
    root = source / plugin
    tools = install_image_tools(package, root if root.is_dir() else None, data_root, fetch=published.fetch)
    tools.get_div = plugin_text_image.get_div
    tools.draw_center_text_by_line = plugin_text_image.draw_center_text_by_line
    package(
        "gsuid_core.utils.image.mys",
        Path(__file__).parent / "plugin_public_ports" / "bbs",
    )
    conversion = package("gsuid_core.utils.image.convert")
    from gsuid_core.utils.plugins_config.gs_config import pic_gen_config

    conversion.pic_quality = segments.pic_quality = pic_gen_config.get_config(
        "PicQuality"
    ).data
    install_conversions(conversion, segments)
    for name in (
        "core_font",
        "draw_center_text_by_line",
        "str_lenth",
        "get_str_size",
        "get_height",
        "number_to_chinese",
    ):
        setattr(conversion, name, getattr(plugin_text_image, name))


def install(plugin, prefix, data_root, *, source_root=None, runtime_mode=None):
    services.reset_services(plugin, prefix)
    reset_adapter_log()
    data_root = Path(data_root).resolve()
    if runtime_mode is None:
        runtime_mode = getattr(
            sys.modules.get("game_profile"), "RUNTIME_MODE", "package"
        )
    source = (
        Path(source_root).resolve()
        if source_root
        else (Path.cwd() / "source").resolve()
    )
    storage_name = plugin
    if source_root and runtime_mode == "package":
        from plugin_meta import PackageLayout

        entry = PackageLayout(source, plugin).resolve_plugin_path(plugin)
        if entry is not None and entry.is_file() and entry.suffix == ".py":
            # Keep the existing SQLite partition when a plugin is one file.
            # SV registration itself uses the stem, as in caller_resolve.
            storage_name = entry.name
    core = package("gsuid_core")
    package("gsuid_core.version").__version__ = core.__version__ = API_VERSION
    install_app_life(package)
    service_store = select_service_profile(
        data_root, storage_name, runtime_mode == "package", lifetime=core.app_life
    )
    triggers, sv, index = services.install_services(package, core, service_store)
    bot, segments = _install_message_api(source, data_root)
    core_config = install_core_config(
        package("gsuid_core.config"), data_root, service_store
    )
    sv.core_config = core_config
    sv.config_sv = core_config.get_config("sv")
    if service_store is not None:
        sv.plugin_config_store = core.config.plugin_config_store
        sv.config_plugins = service_store.get_all()
    handler = _install_handler(core, core_config)
    resource_path = install_data_store(package("gsuid_core.data_store"), data_root)
    install_i18n(package("gsuid_core.i18n"), source_root=source)
    install_logger(package("gsuid_core.logger"), core_config, source_root=source)
    package("gsuid_core.utils", Path(__file__).parent / "plugin_utils")
    install_qrlogin(package, data_root)
    install_status(package)
    downloads = install_downloads(package, data_root)
    install_minigg(package, data_root)
    install_public_api()
    install_pool(package)
    install_settings(package, data_root, plugin)
    install_ai(package, plugin, source=source)
    from plugin_segments import install_segments

    install_segments(package, segments, resource_path)
    from gsuid_core.utils.plugins_config.gs_config import bm_config, sp_config

    handler.sp_config = sp_config
    handler.core_config = core_config
    handler.get_platform_val = core.global_val.get_platform_val
    handler.mark_command_dirty = core.global_val.mark_command_dirty
    bot.enable_forward = sp_config.get_config("EnableForwardMessage").data
    bot.at_sender_pos = sp_config.get_config("AtSenderPos").data
    bot.command_semaphore = sp_config.get_config("CommandSemaphore").data
    bot.button_row_num = bm_config.get_config("ButtonRow").data
    bot.enable_buttons_platform = bot.isb = bm_config.get_config("SendButtonsPlatform").data
    bot.enable_markdown_platform = bot.ism = bm_config.get_config("SendMDPlatform").data
    bot.enable_Template_platform = bot.isc = bm_config.get_config("SendTemplatePlatform").data
    bot.istry = bm_config.get_config("TryTemplateForQQ").data
    bot.RECALL_WAIT_TIMEOUT = 10.0
    bot.RECALL_DISABLE_AFTER_TIMEOUTS = 3
    bot.bm_config = bm_config
    bot.sp_config = sp_config
    bot.to_markdown = segments.to_markdown
    bot.markdown_to_template_markdown = segments.markdown_to_template_markdown
    bot.Button = Button
    bot.ButtonType = ButtonType
    bot.ButtonList = ButtonList
    bot.get_global_val = segments.get_global_val
    sv.plugins_sample = core.config.plugins_sample
    sv.bump_registry_version = triggers.bump_registry_version
    for target in (handler, bot, sv):
        target.Event, target.Message, target.Bot = Event, Message, Bot
    handler.SL, handler.SV, handler.Trigger = sv.SL, sv.SV, triggers.Trigger
    handler.MessageReceive = bot.MessageReceive = MessageReceive
    handler.dispatch_sort_key = triggers.dispatch_sort_key
    handler.get_trigger_index = index.get_trigger_index
    bot.MessageSend, bot.MessageSegment, bot.convert_message = (
        MessageSend,
        segments.MessageSegment,
        segments.convert_message,
    )
    _install_images(plugin, source, data_root, segments)
    install_help(package, data_root, source_root=source)
    exports.bind_messages()
    return downloads
