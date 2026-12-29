"""Opt-in plugin diagnostics. Never register a process handler or keep a log descriptor open."""

import asyncio
from datetime import datetime
import io
import json
import logging
from logging.handlers import TimedRotatingFileHandler
import os
from pathlib import Path
import re
from stat import S_ISREG
import sys

from plugin_logger import LEVELS, _is_denial
from port_errors import Unsupported


_MARKER = "[redacted]"
_NAMES = {value: key.lower() for key, value in LEVELS.items()}
_MAX_LOG_BYTES = 8_000_000


def _directory(path):
    if path.resolve() != path or not path.is_dir():
        raise Unsupported("expected the private diagnostic directory")


def _append(path, item=None):
    _directory(path.parent)
    if path.resolve() != path or path.is_symlink():
        raise Unsupported("unexpected diagnostic path")
    if path.exists():
        info = path.stat()
        if not S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Unsupported("expected a private regular log without hard links")
    with path.open("ab") as stream:
        info = os.fstat(stream.fileno())
        if not S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.path.samestat(info, path.stat()):
            raise Unsupported("diagnostic file changed during open")
        if item is not None:
            payload = (json.dumps(item) + "\n").encode()
            if info.st_size + len(payload) > _MAX_LOG_BYTES:
                raise Unsupported("private log exceeds the read budget")
            stream.write(payload)


def _ignored(event):
    from gsuid_core._trace_collectors import _is_windows_proactor_reset

    error = event.get("exc_info")
    if error is True:
        error = sys.exception()
    elif isinstance(error, tuple) and len(error) >= 2:
        error = error[1]
    if isinstance(error, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
        return True
    # Never stringify arbitrary exceptions, events or their arguments.
    texts = [v if type(v) is str else "" for v in (event.get("exception"), event.get("event"))]
    return any("KeyboardInterrupt" in t or "CancelledError" in t for t in texts) or _is_windows_proactor_reset(
        error, *texts,
    )


class _LogStream(io.TextIOBase):
    """Expose the dated filename and close state without a raw write channel."""

    def __init__(self, path):
        self.name = str(path)


def install_handlers(module, scope):
    root = Path(module.LOG_PATH).absolute()
    owns_record = module.logger._owns_record

    def report_directory():
        # Plugins may redirect reports within their own log tree. Never let
        # a mutable public setting select another profile or a linked folder.
        reports = Path(module.error_mark_path).absolute()
        if (
            reports == root
            or not reports.is_relative_to(root)
            or ".." in reports.parts
            or reports.resolve() != reports
        ):
            raise Unsupported("error reports require a private log subdirectory")
        reports.mkdir(parents=True, exist_ok=True)
        _directory(reports)
        return reports

    class PrivateHandler:
        def _clean(self, record):
            scope.check_active(self._owner)
            if (self._closed or not isinstance(record, logging.LogRecord)
                    or type(record.name) is not str or not (
                        record.name == scope.profile.name or record.name.startswith(scope.profile.name + ".")
                        or owns_record(record))
                    or type(record.levelno) is not int or record.levelno not in _NAMES):
                raise Unsupported("expected a current plugin log record")
            item = logging.LogRecord(scope.profile.name, record.levelno, "", 0, _MARKER, (), None)
            item.levelname = _NAMES[record.levelno].upper()
            return item

    class CollectLogHandler(PrivateHandler, logging.Handler):
        def __init__(self, level=logging.NOTSET):
            self._owner = scope.check_active()
            super().__init__(LEVELS.get(level, level) if isinstance(level, str) else level)

        def emit(self, record):
            self.format(self._clean(record))

    class DailyNamedFileHandler(PrivateHandler, TimedRotatingFileHandler):
        def __init__(self, log_dir, backupCount=0, encoding="utf-8"):
            if Path(log_dir).absolute() != root or encoding.lower().replace("-", "") != "utf8":
                raise Unsupported("daily logs require the private UTF-8 log directory")
            self._owner = scope.check_active()
            self.log_dir = root
            self.base_filename_template = "{date}.log"
            path = root / f"{datetime.now():%Y-%m-%d}.log"
            _append(path)
            # Use the standard midnight/DST calculation, never a persistent
            # file descriptor. All disk writes still go through _append.
            super().__init__(path, when="midnight", backupCount=backupCount, encoding=encoding, delay=True)
            self.delay = False
            self.stream = _LogStream(path)

        def _open(self):
            raise Unsupported("daily logs have no raw file stream")

        def _check_path(self):
            scope.check_active(self._owner)
            path = Path(self.baseFilename)
            if self._closed or path.parent != root or not re.fullmatch(r"\d{4}-\d\d-\d\d\.log", path.name):
                raise Unsupported("expected a current private daily log")
            _directory(root)
            if path.resolve() != path or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
                raise Unsupported("expected an unlinked daily log")
            return path

        def shouldRollover(self, record):
            self._check_path()
            return super().shouldRollover(record)

        def getFilesToDelete(self):
            self._check_path()
            return super().getFilesToDelete()

        def rotate(self, source, dest):
            path = self._check_path()
            target = Path(dest)
            if (Path(source) != path or target.parent != root or self.rotator is not None
                    or not re.fullmatch(re.escape(path.name) + r"\.\d{4}-\d\d-\d\d", target.name)
                    or target.exists() or target.is_symlink() or target.resolve() != target):
                raise Unsupported("expected a new private daily backup")
            super().rotate(str(path), str(target))

        def setStream(self, stream):
            path = self._check_path()
            if not (type(stream) is io.StringIO or (
                type(stream) is _LogStream and stream.name == str(path)
            )) or stream.closed:
                raise Unsupported("daily logs require a private stream")
            return super().setStream(stream)

        def doRollover(self):
            scope.check_active(self._owner)
            if self._closed:
                raise Unsupported("closed daily log handler")
            path = root / f"{datetime.now():%Y-%m-%d}.log"
            _append(path)
            if self.stream is not None:
                self.stream.close()
            self.baseFilename = str(path)
            self.stream = _LogStream(path)

        def emit(self, record):
            clean = self._clean(record)
            level = _NAMES[clean.levelno]
            # Run the plugin's formatter/processor chain on anonymous input.
            # Persist the fixed schema only, never arbitrary formatter output.
            formatted = self.format(clean)
            scope.check_active(self._owner)
            now = datetime.now()
            path = root / f"{now:%Y-%m-%d}.log"
            if self.baseFilename != str(path):
                self.doRollover()
            if self.stream is None or self.stream.closed:
                raise Unsupported("closed daily log stream")
            if type(self.stream) is io.StringIO:
                self.stream.write(formatted + self.terminator)
            else:
                _append(path, dict(timestamp=now.strftime("%m-%d %H:%M:%S"), level=level, event=_MARKER))

        def close(self):
            if self.stream is not None:
                self.stream.close()
                self.stream = None
            super().close()

    def save_error_report_processor(logger, method_name, event_dict):
        scope.check_generation()
        if type(method_name) is not str or method_name.lower() not in ("error", "critical", "exception"):
            return event_dict
        owner = scope.check_active()
        if "plugin" in event_dict and event_dict["plugin"] != scope.profile.name:
            raise Unsupported("error report belongs to another plugin")
        if _ignored(event_dict):
            return event_dict
        scope.check_active(owner)
        reports = report_directory()
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S-%f")
        report = dict(_report_timestamp=stamp, _log_level=method_name, event=_MARKER)
        with (reports / f"error_report_{stamp}.json").open("x", encoding="utf-8") as f:
            json.dump(report, f, indent=4)
        return event_dict

    def handle_exception(exc_type, exc_value, exc_traceback):
        scope.check_active()
        if _is_denial(exc_value) or issubclass(exc_type, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
            raise exc_value
        module.logger.critical(_MARKER)

    def setup_logging():
        raise Unsupported("process-wide logging setup belongs to the host")

    def disable_file_handlers_for_worker() -> None:
        scope.check_active()
        logger = logging.getLogger()
        for handler in list(logger.handlers):
            if not isinstance(handler, DailyNamedFileHandler):
                if not isinstance(handler, logging.FileHandler):
                    continue
                path = Path(handler.baseFilename)
                if not path.is_relative_to(root) or path.resolve() != path:
                    continue
            logger.removeHandler(handler)
            try:
                handler.close()
            except OSError:
                # The filename and driver exception can contain private data.
                sys.stderr.write("[WorkerLog] close file handler failed\n")

    module.CollectLogHandler = CollectLogHandler
    module.DailyNamedFileHandler = DailyNamedFileHandler
    module.save_error_report_processor = save_error_report_processor
    module.handle_exception = handle_exception
    module.setup_logging = setup_logging
    module.disable_file_handlers_for_worker = disable_file_handlers_for_worker
