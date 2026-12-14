"""Worker-local host ports for upstream chat services."""

import base64
import binascii
import asyncio
import inspect
import re
import sys
import uuid
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from enum import StrEnum
from functools import wraps
from io import BytesIO
from os import PathLike
from pathlib import Path
from types import ModuleType

from plugin_settings import install_settings
from plugin_interaction import Conversation, ReplyState, current_conversation, current_prompts
from plugin_image_tools import install_image_tools
from plugin_help import install_help
from plugin_image_fetch import install_image_fetch
from plugin_data_store import install_data_store
from plugin_downloads import install_downloads
from plugin_i18n import install_i18n
from plugin_core_config import install_core_config
from plugin_logger import install_logger
from plugin_adapter_log import GsLogger, LocalLogAdapter, log_segment
from plugin_minigg import install_minigg
from plugin_public_api import API_VERSION, install_public_api
from plugin_public_http import PublishedImages
from plugin_messages import (
    Button,
    ButtonType,
    ButtonList,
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
    NODE_MARK,
    NODE_MAX_DEPTH,
    NODE_MAX_MEDIA,
    TaskContext,
    TraceContext,
    format_node_preview,
    normalize_node_items,
)
from service_settings import select_service_profile
from plugin_service_store import ROUTING_FIELDS
from plugin_app_life import install_app_life
from plugin_ai import install_ai
from plugin_qrlogin import install_qrlogin
from plugin_status import install_status
from plugin_pool import install_pool
from plugin_user_language import bot_get_lang, bot_t
from plugin_outbound import forward_frames, message_list_to_str, without_direct_at
import plugin_trigger
import plugin_text_image
from port_errors import IssuerUnavailable, Unsupported
from target_transport import UnsupportedMessage, current_reply, file_payload, require_private_reply


HANDLED_NO_OUTPUT = object()


class NoMatch(LookupError):
    """No available service accepts this command and conversation."""


_routes = []
_dispatched_callback = ContextVar("dispatched_callback", default=None)
_account_routes = []
_plugin_settings = {}
_services = {}
_service_store = None
_prefix = ""
_plugin = ""
_data_root = None
_source = None
MAX_INPUT_IMAGE_BYTES = 16 * 1024 * 1024
MAX_INPUT_PIXELS = 12_000_000
_MAX_TEXT = 4096
_MAX_PARTS = 32


def package(name, directory=None):
    module = ModuleType(name)
    module.__path__ = [] if directory is None else [str(directory)]
    module.__package__ = name
    sys.modules[name] = module
    parent, _, child = name.rpartition(".")
    if parent and parent in sys.modules:
        setattr(sys.modules[parent], child, module)
    return module


@contextmanager
def registration_scope():
    previous = _routes.copy()
    try:
        yield
    except BaseException:
        # A decorator can replace a route in another module's existing SV.
        # Restore the lookup table together with the active route list.
        old = {(r.sv, r.type, r.head): r for r in previous}
        for route in _routes:
            table = route.sv.TL[route.type]
            prior = old.get((route.sv, route.type, route.head))
            if prior is not None:
                table[route.head] = prior
            elif table.get(route.head) is route:
                del table[route.head]
                if not table:
                    del route.sv.TL[route.type]
        _routes[:] = previous
        plugin_trigger.bump_registry_version()
        raise


@contextmanager
def private_service_registration(plugin):
    """Collect a built-in's native decorators under its own package settings."""
    global _routes, _plugin_settings, _plugin, _service_store
    original = _routes, _plugin_settings, _plugin, _service_store
    _routes, _plugin_settings, _plugin, _service_store = [], {}, plugin, None
    try:
        yield
        _account_routes[:] = [
            route for route in _account_routes if route.sv.self_plugin_name != plugin
        ]
        _account_routes.extend(_routes)
    finally:
        _routes, _plugin_settings, _plugin, _service_store = original


def active_account_routes():
    from gsuid_core.utils._mihoyo_compat import get_core_mihoyo_api

    if get_core_mihoyo_api() is None:
        return _account_routes
    # Keep the built-in account card. Only login routes are deactivated.
    return [r for r in _account_routes if not r.func.__module__.endswith(".core_command.user_login")]


def registration_counts():
    """Counts of distinct services and handlers, including multiple aliases per handler."""
    routes = [*_routes, *(active_account_routes() if _account_routes else ())]
    return {
        "services": len({id(route.sv) for route in routes}),
        "handlers": len({inspect.unwrap(route.func) for route in routes}),
        "triggers": len(routes),
    }


def registered_triggers():
    """List registrations without invoking game code or inspecting any user data."""
    return [
        {
            "service": route.sv.name,
            "handler": route.func.__module__ + "." + route.func.__qualname__,
            "mode": route.type,
            "pattern": route.keyword,
            "prefix": bool(route.prefix),
            "area": route.sv.area,
        }
        for route in (*_routes, *(active_account_routes() if _account_routes else ()))
    ]


def check_redeclaration(instance, options):
    for key, declared in instance._restrictions.items():
        if key in options:
            value = tuple(options[key]) if key.endswith("_list") else options[key]
            if value != declared:
                raise Unsupported("conflicting permission declarations for one name")


def modify_func(func):
    """Wrap one registered callback and retire its invocation-local waiters."""
    generation = sys.modules.get("gsuid_core.app_life")

    @wraps(func)
    async def wrapper(bot, event):
        if generation is not None:
            _active_services(generation)
        # Resolve before awaiting. After cancellation the conversation no
        # longer grants access to the registries, even for cleanup.
        single = Bot.get_instances()
        multi = Bot.get_mutiply_instances()
        groups = Bot.get_mutiply_map()
        try:
            return await func(bot, event)
        except (UnsupportedMessage, Unsupported, IssuerUnavailable, ImportError, NotImplementedError):
            raise
        except Exception as error:
            from gsuid_core.logger import logger

            logger.error("service callback failed")
            logger.exception(error)
            # The dispatcher must distinguish a failed call from a successful
            # command without output. Direct callers observe the native None.
            if _dispatched_callback.get() is wrapper:
                raise
        finally:
            if single.get(bot.session_id) is bot:
                single.pop(bot.session_id)
            if bot.mutiply_tag and multi.get(bot.session_id) is bot:
                multi.pop(bot.session_id)
                if groups.get(bot.temp_gid) == bot.session_id:
                    groups.pop(bot.temp_gid)

    return wrapper


def _game_triggers(public_routes):
    # Never expose the separately authorized account handlers in this index.
    active = set(public_routes)
    services = dict.fromkeys([*_services.values(), *(r.sv for r in public_routes)])
    for service in services:
        for bucket in service.TL.values():
            for route in bucket.values():
                if route in active and route.sv is service:
                    yield route


class SVList:
    def __init__(self):
        self.lst = {}
        self.plugins = {}
        self.detail_lst = {}

    @property
    def get_lst(self):
        return self.lst


def _active_services(generation):
    if sys.modules.get("gsuid_core.app_life") is not generation or generation.retired:
        raise Unsupported("service registry belongs to a stopped generation")


class SV:
    is_initialized = False
    aside = None

    def __new__(cls, name=None, *args, **kwargs):
        if name is None:
            raise ValueError("SV.name is None!")
        _active_services(sys.modules["gsuid_core.app_life"])
        if _service_store is not None and name in _services:
            positional = dict(
                zip(
                    (
                        "pm",
                        "priority",
                        "enabled",
                        "area",
                        "black_list",
                        "white_list",
                        "aside",
                    ),
                    args,
                )
            )
            check_redeclaration(_services[name], {**positional, **kwargs})
            return _services[name]
        return super().__new__(cls)

    def __init__(
        self,
        name="",
        pm=6,
        priority=5,
        enabled=True,
        area="ALL",
        black_list=(),
        white_list=(),
        aside=None,
        **options,
    ):
        if options:
            raise Unsupported("unsupported service options")
        if self.is_initialized:
            if aside is not None:
                self.aside = aside
            return
        self.name = name
        self._generation = sys.modules["gsuid_core.app_life"]
        self._registry = _routes
        self.pm = pm
        self.priority = priority
        self.area = area
        self.enabled = enabled
        self.aside = aside
        self.TL = {}
        self.self_plugin_name = _service_store.name if _service_store else _plugin
        self.white_list, self.black_list = list(white_list), list(black_list)
        self._restrictions = {
            "pm": pm,
            "area": area,
            "black_list": tuple(black_list),
            "white_list": tuple(white_list),
        }
        self._acl_blocked = bool(black_list or white_list)
        if _service_store is not None:
            _service_store.restore("service", self)
            _services[name] = self
            owner = self.self_plugin_name
            self.plugins = _plugin_settings.get(owner) or Plugins(
                owner, allow_empty_prefix=False, _implicit=True
            )
            sys.modules["gsuid_core.sv"].SL.detail_lst.setdefault(
                self.plugins, []
            ).append(self)
        self.is_initialized = True

    def set(self, is_lazy=True, **changes):
        _active_services(self._generation)
        if _service_store is None or _services.get(self.name) is not self:
            raise Unsupported("service management requires the active package")
        _service_store.update("service", self, changes, is_lazy)

    def enable(self):
        self.set(enabled=True)

    def disable(self):
        self.set(enabled=False)

    def _on(
        self,
        type,
        keyword,
        block=False,
        to_me=False,
        prefix=True,
        to_ai="",
        covers=None,
        aliases=None,
        aside=None,
        timeout=60.0,
        background=False,
        background_grace=5.0,
        **options,
    ):
        mode, commands = type, keyword

        def decorate(handler):
            _active_services(self._generation)
            if self._registry is not _routes:
                raise Unsupported("service registration outside its original scope")
            if options:
                raise Unsupported("unsupported trigger options")
            if not to_ai.strip() and (background or timeout != 60.0 or background_grace != 5.0):
                from gsuid_core.logger import logger

                logger.warning("timeout and background options apply only to AI tools")
            if _service_store is None and (not self.enabled or self._acl_blocked):
                raise Unsupported("restricted service")
            words = (commands,) if isinstance(commands, str) else commands
            settings = _plugin_settings.get(self.self_plugin_name)
            prefixes = settings.prefixes if settings else (_prefix,)
            for word in words:
                if not isinstance(word, str):
                    raise ValueError("invalid trigger keyword")
                if word in self.TL:
                    continue
                prefixed = (
                    prefix and prefixes and mode not in {"message", "meta", "file"}
                )
                for literal_prefix in prefixes if prefixed else ("",):
                    route = plugin_trigger.Trigger(
                        mode, word, modify_func(handler), literal_prefix, block, to_me, aside, self
                    )
                    route.ai_description = to_ai
                    route.timeout = timeout
                    route.background = background
                    route.background_grace = background_grace
                    route.covers = covers
                    route.aliases = aliases
                    table = self.TL.setdefault(mode, {})
                    key = literal_prefix + word
                    if key in table:
                        _routes.remove(table[key])
                    table[key] = route
                    _routes.append(route)
                plugin_trigger.bump_registry_version()

            @wraps(handler)
            async def decorated(bot, msg):
                _active_services(self._generation)
                return await handler(bot, msg)

            return decorated

        return decorate

    def register(self, mode, commands, *args, **options):
        return self._on(mode, commands, *args, **options)

    def on_command(self, keyword, *args, **options):
        return self.register("command", keyword, *args, **options)

    def on_fullmatch(self, keyword, *args, **options):
        return self.register("fullmatch", keyword, *args, **options)

    def on_prefix(self, keyword, *args, **options):
        return self.register("prefix", keyword, *args, **options)

    def on_suffix(self, keyword, *args, **options):
        return self.register("suffix", keyword, *args, **options)

    def on_regex(self, keyword, *args, **options):
        return self.register("regex", keyword, *args, **options)

    def on_keyword(self, keyword, *args, **options):
        return self.register("keyword", keyword, *args, **options)

    def on_file(self, file_type, *args, **options):
        return self.register("file", file_type, *args, **options)

    def on_message(self, unique_id=None, *args, **options):
        return self.register(
            "message", str(uuid.uuid4()) if unique_id is None else unique_id, *args, **options
        )

    def on_meta(self, event_name, block=False, aside=None):
        return self.register("meta", event_name, block=block, prefix=False, aside=aside)


class Plugins:
    def __hash__(self):
        return hash(f"{self.name}{self.priority}{self.pm}{self.area}")

    def __eq__(self, other):
        return isinstance(other, Plugins) and (self.name, self.pm, self.priority) == (
            other.name, other.pm, other.priority
        )

    def __getattr__(self, key):
        if key in ROUTING_FIELDS:
            value = self._routing[key]
            return list(value) if isinstance(value, tuple) else value
        raise AttributeError(key)

    def __setattr__(self, key, value):
        if key in ROUTING_FIELDS:
            self.set(**{key: value})
        else:
            object.__setattr__(self, key, value)

    @property
    def prefixes(self):
        # The pinned decorator expands these fields once per registration.
        # A string assigned by Plugins.set remains a string until reload.
        values = deepcopy(self.prefix)
        if "" in values:
            values.remove("")
        if not self.disable_force_prefix:
            values.extend(self.force_prefix)
        if self.allow_empty_prefix:
            values.append("")
        return tuple(dict.fromkeys(values))

    def __new__(cls, name=None, *args, **kwargs):
        if name is None:
            raise ValueError("Plugins.name is None!")
        _active_services(sys.modules["gsuid_core.app_life"])
        if _service_store is not None and name in _plugin_settings:
            positional = dict(
                zip(
                    (
                        "pm",
                        "priority",
                        "enabled",
                        "area",
                        "black_list",
                        "white_list",
                        "bot_white_list",
                        "bot_black_list",
                    ),
                    args,
                )
            )
            check_redeclaration(_plugin_settings[name], {**positional, **kwargs})
            if kwargs.get("force"):
                return super().__new__(cls)
            return _plugin_settings[name]
        return super().__new__(cls)

    def __init__(
        self,
        name="",
        pm=6,
        priority=5,
        enabled=True,
        area="SV",
        black_list=(),
        white_list=(),
        bot_white_list=(),
        bot_black_list=(),
        sv=None,
        prefix=(),
        force_prefix=(),
        disable_force_prefix=False,
        allow_empty_prefix=None,
        force=False,
        alias=(),
        _implicit=False,
        **options,
    ):
        if options or (name != _plugin and (_service_store is None or name != _service_store.name)):
            raise Unsupported("unsupported plugin configuration")
        if getattr(self, "_initialized", False):
            return
        self._generation = sys.modules["gsuid_core.app_life"]
        self.name = name
        self.area = area
        self.pm = pm
        self.priority = priority
        self.enabled = enabled
        prefix = (prefix,) if isinstance(prefix, str) else tuple(prefix)
        force_prefix = tuple(force_prefix)
        self._routing_defaults = {
            "prefix": prefix,
            "force_prefix": force_prefix,
            "disable_force_prefix": disable_force_prefix,
            "allow_empty_prefix": (
                not any((*prefix, *force_prefix))
                if allow_empty_prefix is None
                else allow_empty_prefix
            ),
            "alias": tuple(alias),
        }
        self._routing = self._routing_defaults.copy()
        self.sv = {}
        self.white_list, self.black_list = list(white_list), list(black_list)
        self.bot_white_list, self.bot_black_list = (
            list(bot_white_list),
            list(bot_black_list),
        )
        self._restrictions = {
            "pm": pm,
            "area": area,
            "black_list": tuple(black_list),
            "white_list": tuple(white_list),
            "bot_white_list": tuple(bot_white_list),
            "bot_black_list": tuple(bot_black_list),
        }
        self._acl_blocked = bool(
            black_list or white_list or bot_black_list or bot_white_list
        )
        if _service_store is not None and name == _service_store.name:
            if force and name in _plugin_settings:
                # An omitted argument in a forced reconstruction takes its
                # default value. Check those defaults as well as explicit ACLs.
                check_redeclaration(_plugin_settings[name], self._restrictions)
            _service_store.restore("plugin", self, declared=not _implicit)
        _plugin_settings[name] = self
        self._initialized = True

    def set(self, is_lazy=True, **changes):
        _active_services(self._generation)
        if _service_store is None or _plugin_settings.get(self.name) is not self:
            raise Unsupported("plugin management requires the active package")
        if self.name != _service_store.name:
            raise KeyError(self.name)
        _service_store.update("plugin", self, changes, is_lazy)


class MessageSegment:
    def __add__(self, other):
        return [self, other]

    @staticmethod
    def text(content):
        return Message("text", content)

    @staticmethod
    def image(img):
        from PIL import Image

        if isinstance(img, Image.Image):
            from gsuid_core.segment import pic_quality

            with img.convert("RGB") as rgb:
                data = _encode_image(rgb, quality=pic_quality, subsampling=0)
        elif isinstance(img, str) and img.startswith("http"):
            return Message("image", "link://" + img)
        elif isinstance(img, str) and img.startswith(("file://", "base64://")):
            return Message("image", img)
        else:
            data = _media_bytes(img)
        return Message("image", "base64://" + base64.b64encode(data).decode("ascii"))

    @staticmethod
    def node(content_list):
        items = []
        for part in content_list:
            if isinstance(part, Message):
                items.append(part)
            elif isinstance(part, bytes) or (
                isinstance(part, str)
                and part.startswith(("http", "base64://", "file://"))
            ):
                items.append(MessageSegment.image(part))
            elif not isinstance(part, (bytearray, memoryview)):
                items.append(MessageSegment.text(part))
        return Message("node", items)

    @staticmethod
    def file(content, file_name):
        if isinstance(content, str) and content.startswith("http"):
            return Message("file", f"{file_name}|link://{content}")
        return Message("file", file_payload(_media_bytes(content), file_name))

    @staticmethod
    def buttons(buttons=None):
        import msgspec

        return Message("buttons", msgspec.to_builtins(process_buttons(buttons)))

    @staticmethod
    def template_buttons(template_id):
        return Message("template_buttons", template_id)

    @staticmethod
    def markdown(content, buttons=None):
        parts = [Message("markdown", content)]
        if buttons:
            parts.append(MessageSegment.buttons(buttons))
        return parts

    @staticmethod
    def template_markdown(template_id, para, buttons=None):
        parts = [
            Message("template_markdown", {"template_id": template_id, "para": para})
        ]
        if buttons:
            parts.append(MessageSegment.buttons(buttons))
        return parts

    @staticmethod
    def card(content, card_type="tuwen"):
        return [Message("card", {"type": card_type, "content": content})]

    @staticmethod
    def image_size(size):
        return Message("image_size", size)

    @staticmethod
    def at(user):
        return Message("at", user)

    log = staticmethod(log_segment)

    @staticmethod
    def record(content):
        return Message("record", _media_uri(content))

    @staticmethod
    def video(content):
        return Message("video", _media_uri(content))


def process_buttons(buttons):
    if not buttons:
        return buttons

    def prepare(button):
        if button.prefix and not button._edited:
            button.data = button.prefix + button.data
            button._edited = True
        return button

    first = buttons[0]
    if isinstance(first, list) and (not first or isinstance(first[0], Button)):
        return [[prepare(item) for item in row] for row in buttons]
    return [prepare(item) for item in buttons]


_adapter_log = LocalLogAdapter()


def adapter_log_counts():
    return dict(_adapter_log.counts)


def _image_bytes(value):
    if isinstance(value, str) and value.startswith("base64://"):
        encoded = value[9:]
        if len(encoded) > ((MAX_INPUT_IMAGE_BYTES + 2) // 3) * 4:
            raise UnsupportedMessage("image exceeds response limit")
        try:
            value = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise UnsupportedMessage("invalid encoded image") from exc
    if isinstance(value, PathLike):
        path = Path(value).resolve()
        if not any(
            root and path.is_relative_to(root) for root in (_source, _data_root)
        ):
            raise UnsupportedMessage("image path outside plugin directories")
        with path.open("rb") as stream:
            value = stream.read(MAX_INPUT_IMAGE_BYTES + 1)
    if not isinstance(value, bytes):
        from PIL import Image

        if not isinstance(value, Image.Image):
            raise UnsupportedMessage("unsupported image source")
        value = _encode_image(value)
    if not 0 < len(value) <= MAX_INPUT_IMAGE_BYTES:
        raise UnsupportedMessage("invalid image size")
    if not value.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
        raise UnsupportedMessage("expected an encoded PNG or JPEG")
    return value


def _encode_image(image, **options):
    if not 0 < image.width * image.height <= MAX_INPUT_PIXELS:
        raise UnsupportedMessage("invalid image dimensions")
    stream = BytesIO()
    image.save(stream, format="PNG", **options)
    return stream.getvalue()


def _media_bytes(value):
    if isinstance(value, (str, PathLike)):
        path = Path(value).resolve()
        if not any(
            root and path.is_relative_to(root) for root in (_source, _data_root)
        ):
            raise UnsupportedMessage("media path outside plugin directories")
        with path.open("rb") as stream:
            value = stream.read(MAX_INPUT_IMAGE_BYTES + 1)
    if (
        not isinstance(value, (bytes, bytearray, memoryview))
        or len(value) > MAX_INPUT_IMAGE_BYTES
    ):
        raise UnsupportedMessage("unsupported media payload")
    return bytes(value)


def _media_uri(value):
    if isinstance(value, str) and value.startswith(("base64://", "file://")):
        return value
    return "base64://" + base64.b64encode(_media_bytes(value)).decode("ascii")


def convert_img_sync(img, is_base64=False):
    from PIL import Image

    if not isinstance(img, Image.Image):
        return "base64://" + base64.b64encode(_media_bytes(img)).decode("ascii")
    if not 0 < img.width * img.height <= MAX_INPUT_PIXELS:
        raise UnsupportedMessage("invalid image dimensions")
    stream = BytesIO()
    if img.format == "GIF":
        img.save(stream, format="GIF")
    else:
        from gsuid_core.utils.image.convert import pic_quality

        with img.convert("RGB") as rgb:
            rgb.save(stream, format="JPEG", quality=pic_quality)
    data = _media_bytes(stream.getvalue())
    return "base64://" + base64.b64encode(data).decode("ascii") if is_base64 else data


async def convert_img(img, is_base64=False):
    from gsuid_core.utils.image.convert import _convert_img_sync

    return await _convert_img_sync(img, is_base64)


def worker_font(source, package_name, size):
    """Load a CJK face available to this isolated renderer."""
    from PIL import ImageFont

    repository = Path(source) / package_name
    candidates = [
        *sorted((repository / package_name / "utils" / "fonts").glob("*origin.ttf")),
        *sorted((repository / "utils" / "fonts").glob("*origin.ttf")),
        "msyh.ttc",
        "NotoSansCJK-Regular.ttc",
    ]
    for face in candidates:
        try:
            return ImageFont.truetype(str(face), size)
        except OSError:
            continue
    raise UnsupportedMessage("no CJK font available")


def call_bot():
    """Find the nearest Bot argument on this call stack, as in gsuid_core.bot."""
    frame = sys._getframe(1)
    try:
        while frame is not None:
            arguments = inspect.getargvalues(frame)
            for name in arguments.args:
                value = arguments.locals[name]
                if isinstance(value, Bot):
                    return value
            frame = frame.f_back
    finally:
        del frame
    from gsuid_core.i18n import t

    raise ValueError(t("[GsCore] 当前Session中未找到可用Bot实例..."))


class BotReceiveMode(StrEnum):
    IDLE = "idle"
    SINGLE = "single"
    MULTI = "multi"


class Bot(ReplyState):
    get_lang = bot_get_lang
    t = bot_t

    def __init__(self, bot=None, ev=None, *, is_command=False, target_transport=None, interaction=None):
        self._is_command = is_command
        self._lang = None
        self.ev = ev if ev is not None else Event()
        self.bot = bot
        self.bot_id = self.ev.bot_id
        self.bot_self_id = self.ev.bot_self_id
        self.uid = self.ev.user_id or "0"
        self.bid = self.bot_id or "0"
        self.temp_gid = (
            self.uid if self.ev.user_type == "direct" else self.ev.group_id or "0"
        )
        self.session_id = f"{self.bid}%%%{self.temp_gid}%%%{self.uid}"
        self._target_transport = target_transport
        self._reply_route = None
        self._dispatched = False
        self._record_reply = None
        self._interaction = interaction
        self._prompts = None
        self.receive_tag = False
        self.mutiply_tag = False
        self._waiting = False
        self.init_replies()
        self.messages = []
        self.delivery_attempted = False
        self.part_count = 0
        self._local_logger = GsLogger(self.bot_id, _adapter_log) if bot is None else None
        self.image_size = 0
        self.text_size = 0

    @property
    def logger(self):
        return self.bot.logger if self.bot is not None else self._local_logger

    async def ban(self, user_id, group_id, duration, target_type=None, target_id=None):
        if self.ev.task_event is not None:
            return
        if self.bot is None:
            raise UnsupportedMessage("moderation requires an authorized adapter")
        if target_type is None:
            target_type = self.ev.user_type
        # Native Bot forwards the affected user as the adapter's target.
        await self.bot.ban(user_id, group_id, duration, target_type, str(user_id),
                           self.ev.real_bot_id, self.bot_self_id)

    async def unsend(self, message_id, target_type=None, target_id=None):
        if message_id is None or self.ev.task_event is not None:
            return
        if self.bot is None:
            raise UnsupportedMessage("recall requires an authorized adapter")
        if target_type is None:
            target_type = self.ev.user_type
            target_id = self.ev.user_id if target_type == "direct" else self.ev.group_id
        await self.bot.unsend(message_id, target_type, target_id, self.ev.real_bot_id, self.bot_self_id)

    @property
    def receive_mode(self):
        if self.mutiply_tag:
            return BotReceiveMode.MULTI
        return BotReceiveMode.SINGLE if self.receive_tag else BotReceiveMode.IDLE

    @staticmethod
    def _interaction_identity(event):
        return event._identity(), event.real_bot_id, event.user_pm, event.sender.get("role")

    async def target_send(
        self,
        message,
        target_type,
        target_id,
        at_sender=False,
        sender_id="",
        send_source_group=None,
        wait_recall=False,
    ):
        self.delivery_attempted = True
        if self.bot is not None:
            return await self.bot.target_send(
                message, target_type, target_id, self.ev.real_bot_id, self.ev.bot_self_id,
                self.ev.msg_id, at_sender, sender_id, send_source_group, wait_recall=wait_recall,
            )
        if self._reply_route is not None:
            require_private_reply(self._reply_route, self.ev, target_type, target_id)
            if send_source_group or wait_recall or (sender_id and sender_id != target_id):
                raise UnsupportedMessage("target metadata or recall unsupported")
            return await self.send(message, at_sender=at_sender)
        if at_sender or sender_id or send_source_group or wait_recall:
            raise UnsupportedMessage("target metadata or recall unsupported")
        if isinstance(self._interaction, Conversation):
            target = self._interaction.target
            if (target_type, target_id) != (target.kind, target.recipient):
                raise UnsupportedMessage("recipient is outside the active conversation")
            await self._send_interactive(message, message, None, targeted=True)
            return
        if self._target_transport is None:
            raise UnsupportedMessage("host target delivery unavailable")
        await self._target_transport.send(target_type, target_id, message)

    async def receive_resp(
        self,
        reply=None,
        option_list=None,
        unsuported_platform=False,
        is_mutiply=False,
        is_recive=True,
        timeout=60,
        sep="\n",
        command_tips="请输入以下命令之一:",
        command_start_text="",
        at_sender=False,
    ):
        self.delivery_attempted = True
        if not is_mutiply and not is_recive:
            if option_list and reply is None:
                reply = f"请在{timeout}秒内做出选择..."
            return await self.send_option(
                reply, option_list, unsuported_platform, sep, command_tips,
                command_start_text, at_sender,
            )
        if self._interaction is None and self._prompts is None:
            raise UnsupportedMessage("host interactive replies unavailable")
        with self.register_wait(is_mutiply):
            if self._prompts is not None or isinstance(self._interaction, Conversation):
                (self._prompts or self._interaction).check()
                if option_list and reply is None:
                    reply = f"请在{timeout}秒内做出选择..."
                await self.send_option(
                    reply, option_list, unsuported_platform, sep, command_tips,
                    command_start_text, at_sender,
                )
                if self._prompts is not None:
                    if not await self._prompts.ask(self, timeout):
                        if is_mutiply:
                            raise TimeoutError
                        return None
                if is_mutiply:
                    return await self.wait_multiple(timeout)
                return await self.wait_for_key(timeout)

            # The pull transport supplies one complete event at a time.
            if option_list or at_sender or (reply is not None and not isinstance(reply, str)):
                raise UnsupportedMessage("interactive port accepts plain prompts only")
            if reply:
                await self._interaction.prompt(reply)
            try:
                event = await asyncio.wait_for(self._interaction.receive(is_mutiply), timeout)
            except TimeoutError:
                if is_mutiply:
                    raise
                return None
            self.validate_reply(event)
            if not is_mutiply:
                self.ev = event
            return event

    async def receive_mutiply_resp(
        self,
        reply=None,
        option_list=None,
        unsuported_platform=False,
        timeout=60,
        sep="\n",
        command_tips="请输入以下命令之一:",
        command_start_text="",
    ):
        return await self.receive_resp(
            reply,
            option_list,
            unsuported_platform,
            True,
            True,
            timeout,
            sep,
            command_tips,
            command_start_text,
        )

    def _append(self, value, output, depth=0):
        if isinstance(value, (list, tuple)):
            for part in value:
                self._append(part, output, depth)
            return
        self.part_count += 1
        if self.part_count > _MAX_PARTS:
            raise UnsupportedMessage("too many message parts")
        if isinstance(value, Message):
            if value.type == "node":
                if depth >= 8 or not isinstance(value.data, list):
                    raise UnsupportedMessage("unsupported forward node")
                children = []
                self._append(value.data, children, depth + 1)
                output.append({"node": children})
                return
            kind, value = value.type, value.data
        elif isinstance(value, str) and value.startswith("file://"):
            raise UnsupportedMessage("adapter-local image references cannot be delivered")
        elif isinstance(value, str) and not value.startswith("base64://"):
            kind = "text"
        else:
            kind = "image"

        if kind == "text" and isinstance(value, str):
            if not value.strip():
                return
            if re.search(r"ygl[scl]1_[0-9a-f]{64}", value):
                raise UnsupportedMessage("host credential references cannot be exported")
            self.text_size += len(value)
            if self.text_size > _MAX_TEXT:
                raise UnsupportedMessage("text exceeds response limit")
            output.append({"text": value})
        elif kind == "image":
            raw = _image_bytes(value)
            self.image_size += len(raw)
            if self.image_size > MAX_INPUT_IMAGE_BYTES:
                raise UnsupportedMessage("images exceed response limit")
            output.append({"image": base64.b64encode(raw).decode("ascii")})
        else:
            raise UnsupportedMessage("unsupported message segment")

    def _should_auto_decorate(self, extra_metadata):
        if not self._is_command:
            return False
        if extra_metadata is None:
            return True
        return (
            extra_metadata.get("proactive") is not True
            and extra_metadata.get("speech_channel", "command") == "command"
        )

    def _count_send(self, images, frames):
        if self._dispatched:
            from gsuid_core.global_val import get_platform_val

            counters = get_platform_val(self.ev.real_bot_id, self.ev.bot_self_id)
            counters["image"] += images
            counters["send"] += frames

    async def _send_interactive(self, original, message, metadata, *, targeted=False):
        delivered = await self._interaction.send(self.ev, message)
        if self._record_reply is not None:
            self._record_reply(original, delivered, metadata, targeted=targeted)
        self._count_send(sum(part.type == "image" for part in delivered), 1)

    async def send(self, message, at_sender=False, extra_metadata=None, wait_recall=False):
        self.delivery_attempted = True
        original = message
        ev = self.ev
        decorate = self._should_auto_decorate(extra_metadata)
        if self.bot is not None:
            return await self.bot.target_send(
                message, ev.user_type, ev.user_id if ev.user_type == "direct" else ev.group_id,
                ev.real_bot_id, self.bot_self_id, ev.msg_id, at_sender, ev.user_id,
                ev.group_id, ev.task_id, ev.task_event, extra_metadata=extra_metadata,
                wait_recall=wait_recall, auto_decorate=decorate,
                quote_msg_id=ev.msg_id if decorate else "",
            )
        if decorate and ev.user_type == "group":
            from gsuid_core.utils.plugins_config.gs_config import sp_config

            # YGL's current result schema cannot express mention or reply
            # segments. Never acknowledge a stripped command response.
            if ((ev.user_id or "").strip() and sp_config.get_config("ReplyWithMention").data
                    or (ev.msg_id or "").strip() and sp_config.get_config("ReplyWithQuote").data):
                raise UnsupportedMessage("host cannot deliver configured group reply segments")
        if wait_recall or (extra_metadata and self._record_reply is None):
            raise UnsupportedMessage("host reply metadata or recall unavailable")
        if at_sender and self.ev.user_id and self.ev.user_type != "direct":
            raise UnsupportedMessage("host reply cannot mention the sender")
        if isinstance(message, list) and all(isinstance(item, str) for item in message):
            message = MessageSegment.node(message)
        if self.ev.user_type == "direct":
            parts = message if isinstance(message, (list, tuple)) else [message]
            message = []
            for part in parts:
                if isinstance(part, Message):
                    cleaned, _ = without_direct_at([part])
                    message.extend(cleaned)
                else:
                    message.append(part)
        if isinstance(self._interaction, Conversation):
            await self._send_interactive(original, message, extra_metadata)
            return
        outgoing = []
        previous = self.part_count, self.text_size, self.image_size
        try:
            self._append(message, outgoing)
            mode = sys.modules["gsuid_core.bot"].enable_forward if self._dispatched else "允许"
            frames = forward_frames(outgoing, mode)
            if outgoing and self._record_reply is not None:
                self._record_reply(original, outgoing, extra_metadata)
            images = sum("image" in part for part in outgoing)
            images += sum("image" in child for part in outgoing for child in part.get("node", ()))
            self._count_send(images, len(frames))
            if outgoing and not frames:
                self.delivery_attempted = False
        except Exception:
            self.part_count, self.text_size, self.image_size = previous
            raise
        for frame in frames:
            self.messages.extend(frame)

    async def send_option(
        self,
        reply=None,
        option_list=None,
        unsuported_platform=False,
        sep="\n",
        command_tips="请输入以下命令之一:",
        command_start_text="",
        at_sender=False,
    ):
        self.delivery_attempted = True
        if not option_list:
            if reply:
                await self.send(reply, at_sender)
            return
        if reply is None:
            reply = "请在60秒内做出选择..."
        # The native text-only adapter prints action data only on explicit fallback.
        if not unsuported_platform:
            await self.send(reply, at_sender)
            return
        choices = []
        for row in option_list:
            for option in row if isinstance(row, list) else [row]:
                if isinstance(option, Button):
                    option = option.data
                if not isinstance(option, str):
                    raise UnsupportedMessage("unsupported button")
                choices.append(command_start_text + option)
        if isinstance(reply, list) and all(isinstance(item, str) for item in reply):
            reply = MessageSegment.node(reply)
        await self.send(
            [reply, MessageSegment.text(f"\n{command_tips}\n" + sep.join(choices))],
            at_sender,
        )


def get_res_path(_path=None):
    name = _path
    resources = _data_root / "resources"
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


def plugin_settings(name):
    if name not in _plugin_settings:
        raise ValueError(f"插件{name}不存在!")
    return _plugin_settings[name]


def get_plugin_available_prefix(name):
    if _service_store is None and name == _plugin and name not in _plugin_settings:
        return _prefix
    plugin = plugin_settings(name)
    if not plugin.disable_force_prefix and plugin.force_prefix:
        return plugin.force_prefix[0]
    if plugin.disable_force_prefix and plugin.prefix:
        return plugin.prefix[0]
    return ""


def flush_loaded_service_settings():
    if _service_store is not None:
        _service_store._after_load()


def install(plugin, prefix, data_root, *, source_root=None, runtime_mode=None):
    global _plugin, _prefix, _data_root, _source, _service_store, _adapter_log
    global _routes, _plugin_settings, _services
    # A plugin may retain SL or a decorator across a generation boundary.
    # Never refill the previous generation's mappings with the new services.
    _routes, _plugin_settings, _services = [], {}, {}
    plugin_trigger.bump_registry_version()
    _account_routes.clear()
    _adapter_log = LocalLogAdapter()
    _plugin, _prefix = plugin, prefix
    _data_root = Path(data_root).resolve()
    if runtime_mode is None:
        runtime_mode = getattr(
            sys.modules.get("game_profile"), "RUNTIME_MODE", "package"
        )
    _source = (
        Path(source_root).resolve()
        if source_root
        else (Path.cwd() / "source").resolve()
    )
    owner = plugin
    if source_root and runtime_mode == "package":
        from plugin_meta import PackageLayout

        entry = PackageLayout(_source, plugin).resolve_plugin_path(plugin)
        if entry is not None and entry.is_file() and entry.suffix == ".py":
            # Native SV uses the first installed path component, including .py.
            owner = entry.name
    core = package("gsuid_core")
    package("gsuid_core.version").__version__ = core.__version__ = API_VERSION
    install_app_life(package)
    _service_store = select_service_profile(
        _data_root, owner, runtime_mode == "package", lifetime=core.app_life
    )
    triggers = package("gsuid_core.trigger")
    for name in (
        "Trigger",
        "dispatch_sort_key",
        "registry_version",
        "bump_registry_version",
        "gap_chars",
    ):
        setattr(triggers, name, getattr(plugin_trigger, name))
    sv = package("gsuid_core.sv")
    sv.SVList = SVList
    sv.SL = SVList()
    sv.SL.plugins = _plugin_settings
    sv.SL.lst = _services
    sv.SV = SV
    sv.modify_func = modify_func
    index = package("gsuid_core.trigger_index")
    index.SL, index.SV, index.Event = sv.SL, SV, Event
    index.Trigger = triggers.Trigger
    index.gap_chars, index.registry_version = triggers.gap_chars, triggers.registry_version
    public_routes = _routes
    plugin_trigger.install_index(
        index, lambda: _game_triggers(public_routes),
        lambda: sys.modules.get(index.__name__) is index and not core.app_life.retired,
    )
    sv.Plugins = Plugins

    def current_settings(plugin_name):
        _active_services(core.app_life)
        return plugin_settings(plugin_name)

    def available_prefix(plugin_name):
        _active_services(core.app_life)
        return get_plugin_available_prefix(plugin_name)

    sv.get_plugin_available_prefix = available_prefix
    sv.get_plugin_prefixs = lambda plugin_name: current_settings(plugin_name).prefix
    sv.get_plugin_prefix = lambda plugin_name: sv.get_plugin_prefixs(plugin_name)[0]
    sv.get_plugin_force_prefixs = lambda plugin_name: current_settings(plugin_name).force_prefix
    sv.get_plugin_force_prefix = lambda plugin_name: sv.get_plugin_force_prefixs(plugin_name)[0]
    messages = package("gsuid_core.message_models")
    messages.Button = Button
    messages.ButtonType = ButtonType
    messages.ButtonList = ButtonList
    messages.Message = Message
    from msgspec import json as msgjson

    bot = package("gsuid_core.bot")
    package("gsuid_core.gs_logger").GsLogger = bot.GsLogger = GsLogger
    bot.Bot = Bot
    bot.BotReceiveMode = BotReceiveMode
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
        TaskContext, TraceContext, HttpTraceContext, HttpTraceListItem,
        HttpTraceLogLine, HttpTraceDetail, HttpTraceJsonlRecord,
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
    segments.MessageSegment = MessageSegment
    segments.process_buttons = process_buttons
    core_config = install_core_config(
        package("gsuid_core.config"), _data_root, _service_store
    )
    sv.core_config = core_config
    sv.config_sv = core_config.get_config("sv")
    if _service_store is not None:
        sv.plugin_config_store = core.config.plugin_config_store
        sv.config_plugins = _service_store.get_all()
    from plugin_inbound import decode_inbound_frame

    handler = package("gsuid_core.handler")
    handler.IS_HANDDLE = True

    def set_handle(is_handle):
        from service_settings import _grant

        _active_services(core.app_life)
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
    install_logger(package("gsuid_core.logger"), core_config, source_root=_source)
    install_data_store(package("gsuid_core.data_store"), get_res_path)
    install_i18n(package("gsuid_core.i18n"), source_root=_source)
    package("gsuid_core.utils", Path(__file__).parent / "plugin_utils")
    install_qrlogin(package, _data_root)
    install_status(package)
    downloads = install_downloads(package, _data_root)
    install_minigg(package, _data_root)
    install_public_api()
    pool = install_pool(package)
    install_settings(package, _data_root, plugin)
    install_ai(package)
    from plugin_segments import install_segments

    install_segments(package, segments, get_res_path)
    from gsuid_core.utils.plugins_config.gs_config import sp_config

    handler.sp_config = sp_config
    handler.core_config = core_config
    handler.get_platform_val = core.global_val.get_platform_val
    handler.mark_command_dirty = core.global_val.mark_command_dirty
    bot.enable_forward = sp_config.get_config("EnableForwardMessage").data
    bot.get_global_val = segments.get_global_val
    sv.plugins_sample = core.config.plugins_sample
    sv.bump_registry_version = triggers.bump_registry_version
    for target in (handler, bot, sv):
        target.Event, target.Message, target.Bot = Event, Message, Bot
    handler.SL, handler.SV, handler.Trigger = sv.SL, sv.SV, triggers.Trigger
    handler.MessageReceive = bot.MessageReceive = MessageReceive
    handler.dispatch_sort_key = triggers.dispatch_sort_key
    handler.get_trigger_index = index.get_trigger_index
    bot.MessageSend, bot.MessageSegment, bot.convert_message = MessageSend, MessageSegment, segments.convert_message
    package("gsuid_core.utils.image")
    profile = sys.modules.get("game_profile")
    published = PublishedImages(
        _source,
        plugin,
        verified_urls=profile.STATIC_RESOURCE_URLS
        if getattr(profile, "PUBLIC_RESOURCES_ONLY", False)
        and profile.PACKAGE == plugin
        else None,
    )
    install_image_fetch(package, _data_root, published=published)
    tools = install_image_tools(package, _source, _data_root, fetch=published.fetch)
    tools.get_div = plugin_text_image.get_div
    tools.draw_center_text_by_line = plugin_text_image.draw_center_text_by_line
    package(
        "gsuid_core.utils.image.mys",
        Path(__file__).parent / "plugin_public_ports" / "bbs",
    )
    conversion = package("gsuid_core.utils.image.convert")
    from gsuid_core.utils.plugins_config.gs_config import pic_gen_config

    conversion.pic_quality = segments.pic_quality = pic_gen_config.get_config("PicQuality").data
    conversion.convert_img = convert_img
    conversion.convert_img_sync = convert_img_sync
    conversion._convert_img_sync = pool.to_thread(convert_img_sync)
    for name in (
        "str_lenth",
        "get_str_size",
        "get_height",
        "text2pic",
        "number_to_chinese",
    ):
        setattr(conversion, name, getattr(plugin_text_image, name))
    install_help(package, _data_root, source_root=_source)
    return downloads


def _authorized(subject, event, mapped):
    if not subject.enabled or event.user_pm > subject.pm:
        return False
    restrictions = subject._restrictions
    if subject._acl_blocked and not mapped:
        return False
    actor, room = event.user_id, event.group_id
    denied = restrictions["black_list"]
    allowed = restrictions["white_list"]
    if actor in denied or room in denied:
        return False
    if allowed and allowed != ("",) and actor not in allowed and room not in allowed:
        return False
    bots = {b for b in restrictions.get("bot_white_list", ()) if b}
    excluded = {b for b in restrictions.get("bot_black_list", ()) if b}
    return event.bot_self_id not in excluded and (not bots or event.bot_self_id in bots)


def _match(route, event, mapped):
    kind = event.user_type.upper()
    settings = _plugin_settings.get(_service_store.name if _service_store else _plugin)
    if settings and (
        not _authorized(settings, event, mapped)
        or settings.area not in ("SV", "ALL", kind)
    ):
        return None
    if not _authorized(route.sv, event, mapped):
        return None
    if route.sv.area not in ("ALL", kind) and not (settings and settings.area == "ALL"):
        return None
    if (event.meta_event_type is not None) != (route.type == "meta"):
        return False
    return route.check_command(event)


def command_event(
    text,
    *,
    actor_id="",
    group_id="",
    message_id="",
    adapter_id="astrbot",
    bot_self_id="",
    conversation_id="",
    conversation_kind="",
):
    if conversation_kind == "group" and not group_id:
        group_id = conversation_id
    from plugin_inbound import EventResources, msg_process

    message = MessageReceive(
        user_id=actor_id,
        # Native direct replies have no group. The history key distinguishes
        # None from the empty string used on the SDK command wire.
        group_id=None if conversation_kind == "direct" and not group_id else group_id,
        user_type="group" if group_id else conversation_kind,
        msg_id=message_id,
        bot_id=adapter_id,
        bot_self_id=bot_self_id,
        content=[Message("text", text)],
    )
    incoming = msg_process(message, EventResources())
    # An SDK adapter is an opaque owner-binding identity, including any colon.
    # A host command has no native websocket connection.
    incoming.bot_id = adapter_id
    incoming.WS_BOT_ID = ""
    return incoming


async def dispatch(text, **identity):
    return await dispatch_event(command_event(text, **identity), mapped=False)


async def dispatch_event(incoming, *, mapped, reply_to=None):
    """Dispatch a decoded adapter event. Only trusted adapter inputs can supply roles."""
    from gsuid_core import handler

    if not handler.IS_HANDDLE:
        raise NoMatch
    history = getattr(sys.modules.get("gsuid_core"), "_history", None)
    if history is None:
        return await _dispatch_event(incoming, mapped=mapped, history=None, reply_to=reply_to)
    with history.delivery(incoming):
        if mapped and (incoming.image_id_list or incoming.audio_id_list or incoming.video_id_list or incoming.node):
            sys.modules["gsuid_core._media_scope"].attach(incoming)
        return await _dispatch_event(incoming, mapped=mapped, history=history, reply_to=reply_to)


async def _dispatch_event(incoming, *, mapped, history, reply_to=None):
    from gsuid_core import handler

    original = incoming
    blocked = handler.sp_config.get_config("BlackList").data
    is_meta = incoming.meta_event_type is not None
    missing_prefix = False
    if not is_meta and incoming.raw_text and handler._command_start:
        for prefix in handler._command_start:
            if incoming.raw_text.strip().startswith(prefix):
                incoming = deepcopy(incoming)
                incoming.raw_text = incoming.raw_text.replace(prefix, "", 1)
                break
        else:
            missing_prefix = True
    private = [route for route in _account_routes if route.check_command(incoming)]
    if incoming is not original and not private and any(route.check_command(original) for route in _account_routes):
        raise Unsupported("command prefix conflicts with a reserved account input")
    if reply_to is not None:
        # Native follow-ups reach waiters before prefix and cooldown checks.
        # Keep private account inputs out of ordinary dialogue history.
        if private or is_meta:
            raise Unsupported("reserved input cannot satisfy a conversation waiter")
        reply_to.accept_event(original)
        return HANDLED_NO_OUTPUT
    record = None
    if not is_meta and history is not None:
        if not private:
            record = history.record_inbound(original)
        handler.get_platform_val(incoming.real_bot_id, incoming.bot_self_id)["receive"] += 1
        delay = handler.sp_config.get_config("SameUserEventCD").data
        if delay and handler.cooldown_tracker.is_on_cooldown(incoming.user_id, delay):
            raise NoMatch
    if missing_prefix or incoming.group_id in blocked or incoming.user_id in blocked:
        raise NoMatch
    if private:
        # Never send a reserved account input to a game's generic message listeners.
        from plugin_account_intake import require_account_owner

        if incoming.user_type != "direct" or incoming.group_id:
            raise Unsupported("account intake requires a private conversation")
        require_account_owner(incoming.bot_id, incoming.user_id)
        active = active_account_routes()
        routes = [route for route in private if route in active]
        if not routes:
            # A provider must use the sealed private delivery path. Never relay
            # a deactivated login command to ordinary event listeners.
            raise Unsupported("account provider requires a private host route")
    else:
        from gsuid_core.trigger_index import get_trigger_index

        routes = dict.fromkeys(get_trigger_index().candidates(incoming))
    matched = []
    for route in routes:
        try:
            if _match(route, incoming, mapped):
                matched.append(route)
        except re.error:
            # A malformed upstream regex must not suppress unrelated callbacks.
            _adapter_log.counts["ERROR"] += 1
    listeners = [route for route in matched if route.type == "message"]
    commands = sorted(
        (route for route in matched if route.type != "message"),
        key=lambda r: plugin_trigger.dispatch_sort_key(r, r.sv.priority),
    )
    if record is not None:
        history.mark_commands(incoming, commands)
    if not is_meta and incoming.at and any(
        incoming.at.startswith(prefix) for prefix in handler.sp_config.get_config("ShieldQQBot").data
    ):
        commands = []
    # Native queues callbacks only through the first blocking trigger. All
    # command keys and counts are visible by the time a listener runs.
    conversation = current_conversation()
    http = conversation is not None and conversation.http
    for index, route in enumerate(commands):
        if route.block or http:
            commands = commands[:index + 1]
            break
    keys = {}
    if history is not None and not is_meta:
        keys = history.prepare_commands(record, commands)
        for route in commands:
            await handler.count_data(incoming, route)
    parts = []
    bytes_used = text_used = part_count = 0
    first_error = None
    delivery_attempted = False
    if conversation is not None and conversation.admitted is not None and (listeners or commands):
        conversation.admitted.set_result(True)
        await asyncio.sleep(0)
        conversation.check()
    for route in (*listeners, *commands):
        event = deepcopy(incoming)
        if route.type == "meta":
            event.command = route.keyword
        else:
            event = await route.get_command(event)
        event.task_id = str(uuid.uuid4())
        if http and route.type != "message":
            event.task_event = asyncio.Event()
        # Meta callbacks use the ordinary Bot channel, without command reply
        # mentions or quotes, even when the event has a group and message ID.
        bot = Bot(ev=event, is_command=route.type not in ("message", "meta"), interaction=conversation)
        bot._prompts = current_prompts()
        bot._dispatched = history is not None
        bot._reply_route = current_reply()
        bot.messages = parts
        bot.part_count = part_count
        bot.text_size, bot.image_size = text_used, bytes_used
        dispatch_token = _dispatched_callback.set(route.func)
        try:
            # Native command_with_aside awaits the callback for its effects.
            # A returned object alone is never an outbound chat message.
            with history.command(record, keys.get(route), bot, incoming) if history and not is_meta else nullcontext():
                await route.func(bot, event)
            delivery_attempted |= bot.delivery_attempted
        except (UnsupportedMessage, Unsupported, IssuerUnavailable, ImportError, NotImplementedError):
            raise
        except Exception as exc:
            if first_error is None:
                first_error = exc
            _adapter_log.counts["ERROR"] += 1
        finally:
            bot._reply_route = None
            bot._dispatched = False
            _dispatched_callback.reset(dispatch_token)
        text_used, bytes_used = bot.text_size, bot.image_size
        part_count = bot.part_count
    if not parts:
        if first_error is not None:
            raise first_error
        active = current_conversation() or current_prompts()
        if active is not None and active.sent:
            return HANDLED_NO_OUTPUT
        if not commands:
            raise NoMatch
        if not delivery_attempted:
            return HANDLED_NO_OUTPUT
        raise UnsupportedMessage("handler produced no deliverable content")
    return parts
