"""Exercise explicit diagnostic handlers only, with synthetic records."""

import asyncio
from dataclasses import asdict
from datetime import date
from io import StringIO
import json
import logging
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch


def record(name="Example"):
    return logging.LogRecord(name, logging.INFO, "fixture.py", 1, "[redacted]", (), None)


async def handler_cases():
    from gsuid_core import config, logger as log, models

    assert log.core_config is config.core_config
    for name in ("Event", "Message", "HttpTraceDetail", "HttpTraceLogLine", "HttpTraceListItem",
                 "TraceContext", "HttpTraceContext"):
        assert getattr(log, name) is getattr(models, name)
    seq = log.log_seq
    assert await log.clean_log() is None and log.log_seq == seq
    trace = log.TraceLogEntry("12:00", "info", "[redacted]")
    http = log.HttpTraceLogEntry("12:00", "info", "[redacted]", "Example")
    assert http.plugin == "Example" and trace.timestamp == http.timestamp
    assert trace.level == http.level and trace.event == http.event
    captured = []

    class Observe(logging.Formatter):
        def format(self, item):
            captured.append([item.levelname, item.getMessage()])
            return ""

    collect = log.CollectLogHandler(level=logging.INFO)
    assert collect.level == 20
    collect.setFormatter(Observe())
    daily = log.DailyNamedFileHandler(log.LOG_PATH, backupCount=2)
    try:
        collect.emit(record())
        assert captured == [["INFO", "[redacted]"]]
        forwarded = []

        class Severity(logging.Formatter):
            def format(self, item):
                forwarded.append(item.levelno)
                return ""

        collect.setFormatter(Severity())
        bound = log.logger.bind(scope="probe")
        bound.addHandler(collect)
        try:
            bound.debug("below handler level")
            bound.info("forwarded")
        finally:
            bound.removeHandler(collect)
        assert forwarded == [logging.INFO]
        expected = log.LOG_PATH / f"{date.today()}.log"
        assert Path(daily.baseFilename) == expected and daily.backupCount == 2
        assert daily.when == "MIDNIGHT" and daily.interval == 86400
        assert daily.computeRollover(1720000000) > 1720000000
        assert not daily.shouldRollover(record()) and not daily.getFilesToDelete()
        assert daily.rotation_filename(str(expected)) == str(expected)
        stream = StringIO()
        daily.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        original = daily.setStream(stream)
        assert daily.setStream(stream) is None
        assert daily.handle(record()) and stream.getvalue() == "INFO [redacted]\n"
        assert daily.setStream(original) is stream
        stream.close()
        daily.setFormatter(logging.Formatter('{"event":"%(message)s","level":"info"}'))
        assert daily.handle(record())
        daily.flush()
        previous = daily.stream
        daily.doRollover()
        assert previous.closed and not daily.stream.closed
        row = json.loads(expected.read_bytes().splitlines()[-1])
        assert row["event"] == "[redacted]" and row["level"] == "info"
        sink = logging.FileHandler(log.LOG_PATH / "local.log", encoding="utf8")
        try:
            with patch.object(logging.root, "handlers", [daily, sink, collect]):
                assert log.disable_file_handlers_for_worker() is None
                assert logging.root.handlers == [collect]
                assert daily.stream is None and sink.stream is None
                assert log.disable_file_handlers_for_worker() is None
        finally:
            sink.close()
    finally:
        collect.close()
        daily.close()
    assert daily.stream is None

    def reports():
        return set(log.error_mark_path.glob("error_report_*.json"))

    before = reports()
    for level, event in (
        ("debug", {}), ("error", {"exc_info": asyncio.CancelledError()}),
        ("error", {"exc_info": (KeyboardInterrupt, KeyboardInterrupt(), None)}),
        ("critical", {"event": "CancelledError"}), ("exception", {"exception": "KeyboardInterrupt"}),
        ("error", {"event": "_ProactorBasePipeTransport._call_connection_lost 10054"}),
    ):
        assert log.save_error_report_processor(None, level, event) is event
    assert reports() == before
    entry = {"event": "[redacted]", "exc_info": ValueError("local"), "_logger": object()}
    assert log.save_error_report_processor(None, "exception", entry) is entry
    report, = reports() - before
    data = json.loads(report.read_bytes())
    assert report.stem == "error_report_" + data.pop("_report_timestamp")
    assert data == {"event": "[redacted]", "_log_level": "exception"}
    assert log.handle_exception(ValueError, ValueError("local"), None) is None
    return dict(log=asdict(trace), http=asdict(http), captured=captured, report=data)


def handler_boundaries(denied, links):
    import plugin_logger_handlers as handlers
    from plugin_logger import ProfileDiagnostics, ProfileLogger
    from gsuid_core import logger as log
    from service_settings import management_scope

    process = sys.excepthook, tuple(logging.root.handlers), logging.root.level, asyncio.sleep
    denied(log.setup_logging)
    denied(log.disable_file_handlers_for_worker)
    denied(log.CollectLogHandler)
    denied(log.DailyNamedFileHandler, log.LOG_PATH)
    denied(log.save_error_report_processor, None, "error", {})
    denied(log.handle_exception, RuntimeError, RuntimeError("fixture"), None)

    class Secret:
        def __str__(self):
            raise AssertionError("formatter read private input")

    with management_scope(writable=True):
        foreign = logging.FileHandler(log.LOG_PATH.parent / "outside.log", delay=True)
        try:
            with patch.object(logging.root, "handlers", [foreign]):
                log.disable_file_handlers_for_worker()
                assert logging.root.handlers == [foreign] and not foreign._closed
        finally:
            foreign.close()
        denied(log.DailyNamedFileHandler, log.LOG_PATH.parent)
        denied(log.DailyNamedFileHandler, log.LOG_PATH, 0, "utf-16")
        denied(log.save_error_report_processor, None, "error", {"plugin": "Foreign"})
        daily = log.DailyNamedFileHandler(log.LOG_PATH)
        collect = log.CollectLogHandler()
        path = Path(daily.baseFilename)
        denied(daily.setStream, sys.stdout)
        denied(daily.rotate, path, path.parent.parent / "outside")
        denied(daily.rotate, path.parent / "other", path)
        foreign_logger = ProfileLogger(ProfileDiagnostics(None, "INFO"))
        foreign_logger.addHandler(collect)
        try:
            denied(foreign_logger.info, "foreign")
        finally:
            foreign_logger.removeHandler(collect)
        marker = "sensitive"
        item = record()
        item.msg, item.args, item.secret = Secret(), (Secret(),), marker
        for handler in (daily, collect):
            denied(handler.emit, record("Other"))
            handler.emit(item)
        before = set(log.error_mark_path.iterdir())
        event = {"event": Secret(), "exception": Secret(), "detail": marker, "exc_info": ValueError(marker)}
        assert log.save_error_report_processor(None, "critical", event) is event
        report, = set(log.error_mark_path.iterdir()) - before
        assert marker not in report.read_text() and marker not in path.read_text()
        assert json.loads(report.read_bytes())["event"] == "[redacted]"
        redirected = log.LOG_PATH / "private" / "reports"
        with patch.object(log, "error_mark_path", redirected):
            log.save_error_report_processor(None, "error", event)
            saved, = redirected.glob("error_report_*.json")
            assert json.loads(saved.read_bytes())["event"] == "[redacted]"
        for outside in (log.LOG_PATH.parent, log.LOG_PATH / ".." / "outside"):
            with patch.object(log, "error_mark_path", outside):
                denied(log.save_error_report_processor, None, "error", event)
        assert not (log.LOG_PATH.parent / "outside").exists()
        original = path.read_bytes()
        info = SimpleNamespace(st_mode=path.stat().st_mode, st_nlink=2)
        files = SimpleNamespace(fstat=lambda fd: info, path=os.path)
        with patch.object(handlers, "os", files):
            denied(daily.emit, item)
            denied(daily.doRollover)
        assert path.read_bytes() == original
        if links:
            alias = path.with_suffix(".linked")
            alias.hardlink_to(path)
            try:
                denied(daily.emit, item)
                denied(daily.doRollover)
            finally:
                alias.unlink()

        backup = Path(daily.rotation_filename(str(path) + ".2000-01-02"))
        daily.rotate(path, backup)
        assert not path.exists() and backup.read_bytes() == original
        daily.doRollover()
        denied(daily.rotate, path, backup)
        assert path.is_file() and backup.read_bytes() == original

    with management_scope(writable=True):
        denied(collect.emit, item)
        denied(daily.emit, item)
        denied(daily.doRollover)
        denied(daily.shouldRollover, item)
        denied(daily.getFilesToDelete)
        denied(daily.setStream, StringIO())
    collect.close()
    daily.close()
    assert process == (sys.excepthook, tuple(logging.root.handlers), logging.root.level, asyncio.sleep)
