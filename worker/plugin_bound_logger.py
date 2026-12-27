"""structlog's public API over an isolated logging hierarchy per worker generation."""

from hashlib import sha256
import logging
import sys

from structlog import DropEvent
from structlog.stdlib import BoundLogger


LEVELS = {
    "TRACE": 5,
    "DEBUG": 10,
    "INFO": 20,
    "SUCCESS": 25,
    "WARNING": 30,
    "ERROR": 40,
    "CRITICAL": 50,
}

_LEVEL_NAMES = {value: key for key, value in LEVELS.items()}
_ALIASES = {"warn": "warning", "exception": "error", "fatal": "critical"}


class TraceCapableBoundLogger(BoundLogger):
    def _proxy_to_logger(self, method_name, event=None, *args, **kwargs):
        # GsCore adds two methods to logging.Logger globally. Preserve the
        # processor names on explicitly supplied loggers without patching it.
        if method_name in ("trace", "success") and isinstance(self._logger, logging.Logger):
            if args:
                kwargs["positional_args"] = args
            try:
                positional, named = self._process_event(method_name, event, kwargs)
            except DropEvent:
                return None
            return self._logger.log(LEVELS[method_name.upper()], *positional, **named)
        return super()._proxy_to_logger(method_name, event, *args, **kwargs)

    def trace(self, event, *args, **kwargs):
        self._proxy_to_logger("trace", event, *args, **kwargs)

    def success(self, event, *args, **kwargs):
        self._proxy_to_logger("success", event, *args, **kwargs)


class _LocalRecord(logging.LogRecord):
    # Keep the generation marker out of the payload visible to formatters.
    __slots__ = ("source",)


class _LocalLogger(logging.Logger):
    """No shared manager, global level registration or application handlers."""

    def trace(self, message, *args, **kwargs):
        self.log(LEVELS["TRACE"], message, *args, **kwargs)

    def success(self, message, *args, **kwargs):
        self.log(LEVELS["SUCCESS"], message, *args, **kwargs)

    def setLevel(self, level):
        if isinstance(level, str):
            level = LEVELS.get(level, level)
        super().setLevel(level)

    def callHandlers(self, record):
        # Callers can submit their own LogRecord to handle() or callHandlers().
        # Never forward it, its arguments or its custom attributes to a sink.
        level = record.levelno
        if type(level) is not int or level not in _LEVEL_NAMES:
            raise ValueError("unsupported diagnostic level")
        clean = _LocalRecord(self.name, level, "", 0, "[redacted]", (), None)
        clean.source = self.manager.record_source
        clean.levelname = _LEVEL_NAMES[level]
        super().callHandlers(clean)


class _DiagnosticsHandler(logging.Handler):
    def __init__(self, diagnostics):
        super().__init__(LEVELS["TRACE"])
        self._diagnostics = diagnostics

    def emit(self, record):
        frame = sys._getframe(1)
        while frame.f_back and frame.f_globals.get("__name__") in (
            __name__, "logging", "structlog.stdlib",
        ):
            frame = frame.f_back
        self._diagnostics.record(_LEVEL_NAMES[record.levelno], frame)


def _profile_sink(diagnostics):
    root = logging.RootLogger(logging.INFO)
    root.addHandler(logging.NullHandler())
    manager = logging.Manager(root)
    manager.setLoggerClass(_LocalLogger)
    manager.record_source = object()
    root.manager = manager
    sink = manager.getLogger("GsCore")
    sink.setLevel(LEVELS["TRACE"])
    sink.addHandler(_DiagnosticsHandler(diagnostics))
    return sink


class ProfileLogger(TraceCapableBoundLogger):
    """Share levels and handlers across binds, retaining only hashed key names."""

    def __init__(self, diagnostics, keys=(), *, sink=None):
        super().__init__(sink if sink is not None else _profile_sink(diagnostics), (), {})
        self._diagnostics = diagnostics
        self._keys = frozenset(keys)

    @staticmethod
    def _key(key):
        return sha256(key.encode("utf-8")).digest()

    def _owns_record(self, record):
        return type(record) is _LocalRecord and record.source is self._logger.manager.record_source

    def _with_keys(self, keys):
        return ProfileLogger(self._diagnostics, keys, sink=self._logger)

    def bind(self, **fields):
        return self._with_keys(self._keys.union(map(self._key, fields)))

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
        return self._with_keys(remaining)

    def try_unbind(self, *keys):
        return self._with_keys(self._keys.difference(map(self._key, keys)))

    def _proxy_to_logger(self, method_name, event=None, *args, **kwargs):
        if event is None and self._key("event") not in self._keys:
            raise KeyError("event")
        level = LEVELS[_ALIASES.get(method_name, method_name).upper()]
        if self._logger.isEnabledFor(level):
            self._logger.handle(logging.LogRecord(self.name, level, "", 0, "[redacted]", (), None))

    async def _dispatch_to_sync(self, meth, event, args, kw):
        # A severity update is local. Run it on the calling task so a trace
        # cannot lose its owner or inherit a different command's grant.
        meth(event, *args, **kw)
