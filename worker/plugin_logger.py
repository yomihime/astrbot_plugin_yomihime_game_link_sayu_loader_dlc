"""Bounded profile diagnostics with the native logger call surface."""

from collections import Counter, deque
from functools import wraps
from hashlib import sha256
from pathlib import Path
import re
import sys
from threading import Lock
from typing import Any, Optional, Protocol
from zlib import crc32

from port_errors import Unsupported
from target_transport import UnsupportedMessage


LEVELS = {
    "TRACE": 5,
    "DEBUG": 10,
    "INFO": 20,
    "SUCCESS": 25,
    "WARNING": 30,
    "ERROR": 40,
    "CRITICAL": 50,
}

_MARK = re.compile(r"⟦([^⟧]+)⟧")
_CORE = "SayuCore"
_DENIAL = (Unsupported, UnsupportedMessage, PermissionError)


def _is_denial(error):
    return isinstance(error, _DENIAL) or (
        isinstance(error, ExceptionGroup) and error.subgroup(_DENIAL) is not None
    )


def hl_plugin(name: str) -> str:
    return f"⟦{name}⟧"


def strip_plugin_marks(text: str) -> str:
    return _MARK.sub(r"\1", text)


def resolve_plugin_from_pathname(pathname: str) -> str:
    # Keep the caller's path purely lexical. Neither read nor cache it.
    try:
        parts = Path(pathname).parts
    except (TypeError, ValueError):
        return _CORE
    for parent, name in zip(parts, parts[1:]):
        if parent in {"plugins", "buildin_plugins"}:
            if name == "__pycache__":
                return _CORE
            return name.removesuffix(".py") or _CORE
    return _CORE


def _origin(name):
    label = (name or "").strip()
    return _CORE if label.lower() in {"", "core", "sayucore", "gscore"} else label


def format_plugin_name_badge(name: str, *, pad_width: Optional[int] = None) -> str:
    """Return native ANSI markup to the caller without installing a console sink."""
    label = _origin(name)
    if label == _CORE:
        color = "\x1b[2m\x1b[37m"
    else:
        palette = (36, 34, 32, 35, 33, 96, 94, 92, 95, 93, 36, 32)
        index = crc32(label.encode()) % len(palette)
        color = ("\x1b[1m" if index >= 10 else "") + f"\x1b[{palette[index]}m"
    if pad_width and pad_width > 0:
        if len(label) > pad_width:
            label = label[: max(1, pad_width - 1)] + "…"
        else:
            label = label.ljust(pad_width)
    return "{" + color + label + "\x1b[0m}"


def format_origin_badge(name: str) -> str:
    return format_plugin_name_badge(name, pad_width=18)


class TraceCapableLogger(Protocol):
    def trace(self, event: Any, *args: Any, **kwargs: Any) -> None: ...
    def debug(self, event: Any, *args: Any, **kwargs: Any) -> None: ...
    def info(self, event: Any, *args: Any, **kwargs: Any) -> None: ...
    def warning(self, event: Any, *args: Any, **kwargs: Any) -> None: ...
    def error(self, event: Any, *args: Any, **kwargs: Any) -> None: ...
    def critical(self, event: Any, *args: Any, **kwargs: Any) -> None: ...
    def exception(self, event: Any, *args: Any, **kwargs: Any) -> None: ...
    def success(self, event: Any, *args: Any, **kwargs: Any) -> None: ...
    def bind(self, **new_values: Any) -> "TraceCapableLogger": ...
    def new(self, **new_values: Any) -> "TraceCapableLogger": ...
    def unbind(self, *keys: str) -> "TraceCapableLogger": ...


class ProfileDiagnostics:
    def __init__(self, source_root, level):
        self.root = Path(source_root).resolve() if source_root else None
        self.configured_level = level.upper()
        self.recent = deque(maxlen=64)
        self.counts = Counter()
        self.lock = Lock()
        self.trace = None

    def record(self, level, caller):
        # Native history collects TRACE and above regardless of console thresholds.
        site = None
        if self.root is not None:
            filename = Path(caller.f_code.co_filename)
            if (
                filename.is_absolute()
                and filename.suffix == ".py"
                and filename.is_relative_to(self.root)
            ):
                site = (filename.relative_to(self.root).as_posix(), caller.f_lineno)
        # Arbitrary user text, exception messages, formatting arguments, bound
        # values and authentication headers never enter the diagnostics.
        with self.lock:
            self.recent.append((level, site))
            self.counts[level] = min(2**63 - 1, self.counts[level] + 1)
        if self.trace is not None:
            self.trace.severity(level)


class ProfileLogger:
    def __init__(self, diagnostics, keys=()):
        self._diagnostics = diagnostics
        self._keys = frozenset(keys)

    @staticmethod
    def _key(key):
        return sha256(key.encode("utf-8")).digest()

    def bind(self, **fields):
        return TraceCapableBoundLogger(
            self._diagnostics, self._keys.union(map(self._key, fields))
        )

    def new(self, **fields):
        self._keys = frozenset()
        return self.bind(**fields)

    def unbind(self, *keys):
        remaining = set(self._keys)
        for key in keys:
            digest = self._key(key)
            if digest not in remaining:
                raise KeyError(key)
            remaining.remove(digest)
        return TraceCapableBoundLogger(self._diagnostics, remaining)


class TraceCapableBoundLogger(ProfileLogger):
    """A bound profile view, without a global structlog or logging handler."""


def _log_method(level):
    def log(self, event=None, *args, **kwargs):
        if event is None and self._key("event") not in self._keys:
            raise KeyError("event")
        self._diagnostics.record(level, sys._getframe(1))

    return log


for _severity in LEVELS:
    setattr(ProfileLogger, _severity.lower(), _log_method(_severity))

ProfileLogger.exception = _log_method("ERROR")
ProfileLogger.warn = ProfileLogger.warning


logger = ProfileLogger(ProfileDiagnostics(None, "INFO"))


def install_logger(module, core_config, *, source_root=None):
    global logger
    from plugin_i18n import _framework, export_log_emoji
    from plugin_log_processors import install_processors

    settings = core_config.get_config("log")
    diagnostics = ProfileDiagnostics(source_root, settings.get("level", "INFO"))
    logger = module.logger = ProfileLogger(diagnostics)

    def handle_exceptions(async_function):
        @wraps(async_function)
        async def wrapper(*args, **kwargs):
            try:
                return await async_function(*args, **kwargs)
            except Exception as error:
                if _is_denial(error):
                    raise
                # Never format the exception, its arguments or the plugin callback.
                diagnostics.record("ERROR", sys._getframe(1))
                return None

        return wrapper

    def emoji_for_origin(plugin_name: str) -> str:
        emoji = module.LOG_MODULE_EMOJI
        label = _origin(plugin_name)
        if label == _CORE:
            return emoji.get("core") or "🌱"
        key = label.lower().replace("-", "_").replace(" ", "_")
        return emoji.get(key) or emoji.get("plugin") or "🔌"

    module.TraceCapableLogger = TraceCapableLogger
    module.TraceCapableBoundLogger = TraceCapableBoundLogger
    module.handle_exceptions = handle_exceptions
    module.hl_plugin = hl_plugin
    module.strip_plugin_marks = strip_plugin_marks
    module.resolve_plugin_from_pathname = resolve_plugin_from_pathname
    module.format_plugin_name_badge = format_plugin_name_badge
    module.format_origin_badge = format_origin_badge
    module.emoji_for_origin = emoji_for_origin
    install_processors(module)
    if module.__name__ == "gsuid_core.logger":
        from gsuid_core import data_store, i18n
        from plugin_trace import install_trace

        diagnostics.trace = install_trace(module)
        module.get_res_path = data_store.get_res_path
        module.error_mark_path = data_store.error_mark_path
        module.LOG_PATH = data_store.get_res_path() / "logs"
        module.t = i18n.t
        module.starts_with_emoji = i18n.starts_with_emoji
        export_log_emoji(module, lambda: i18n.LOG_MODULE_EMOJI)
    else:
        export_log_emoji(module, lambda: dict(_framework()["emoji"]))
    return diagnostics
