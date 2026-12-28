"""Offline traces for local handlers and HTTP middleware."""

import asyncio
import json
import logging
import os
import sys
from dataclasses import asdict
from datetime import date
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def _filters():
    from gsuid_core import http_trace_middleware as trace

    paths = ["", "/api///", "/apiary", "/api/logs/one", "/api/logstuff", "/api/v1/agent/chat/stream/text",
             "/api/image/a", "/api/persona/sample/avatar", "/api/system/health", "/api/probe/test",
             "/api/mcp/call", "/mcp", "/api/brand", "/api/auth/me"]
    results = {}
    for value in paths:
        path = trace.norm_http_path(value)
        results[value] = (path, trace.is_api_http_path(path), trace.is_http_trace_excluded(path),
                          trace.is_http_trace_excluded(path, "POST"))
    assert results["/api/mcp/call"][-1] and results["/api/brand"][-2:] == (True, False)
    assert len(trace.norm_http_path("/api/" + "x" * 2048)) == 2048
    query = trace.redact_query_string(b"page=2&api_key=fixture&CODE=fixture&blank=&page=3&token=fixture")
    preview = trace.preview_response_body(b'[{"api_key":"fixture","test":"visible"}]')
    assert "fixture" not in query + preview and "visible" in preview
    assert trace.preview_response_body(b"x" * 4097) == "x" * 4096 + "…"
    return dict(paths=results, query=query, preview=preview)


async def middleware_checks():
    from gsuid_core import http_trace_archive as archive
    from gsuid_core import http_trace_middleware as trace
    from gsuid_core import logger

    result = _filters()
    collector = logger.http_trace_collector
    for case, status in (("ok", 201), ("disconnect", 499), ("stream", 201), ("error", 500), ("cancel", 499)):
        sent = []
        scope = dict(type="http", path="/api/probe/sample", method="GET", headers=[])

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        async def app(request, receive, send):
            nonlocal tid
            assert request is scope
            tid, = collector.get_active_traces()
            logger.logger.error("local")
            if case == "cancel":
                raise asyncio.CancelledError
            if case == "error":
                raise ValueError("fixture")
            if case == "disconnect":
                await receive()
            headers = [(b"content-type", b"text/event-stream")] if case == "stream" else []
            await send(dict(type="http.response.start", status=201, headers=headers))
            assert ("stream" == case) == (not collector.get_active_traces())
            await send(dict(type="http.response.body", body=b"", more_body=True))
            await send(dict(type="http.response.body", body=b""))

        tid = None
        try:
            await trace.HttpTraceMiddleware(app)(scope, receive, send)
        except asyncio.CancelledError:
            assert case == "cancel"
        except ValueError:
            assert case == "error"
        else:
            assert case not in {"cancel", "error"}
            assert dict(sent[0]["headers"])[b"x-http-trace-id"].decode() == tid
        assert not collector.get_active_traces()
        archive.flush_http_trace_writes()
        row = archive.get_http_trace_from_jsonl(tid)
        assert row["status_code"] == status and row["error_count"] == 1
        result[case] = {k: row[k] for k in ("status", "method", "status_code", "log_count", "error_count")}
    return result


async def check_middleware_boundaries():
    import httpx
    from gsuid_core import http_trace_archive as archive
    from gsuid_core import http_trace_middleware as trace
    from gsuid_core.app_life import app as plugin_app
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from service_settings import management_scope

    forwarded = []
    kept = []
    scope = dict(type="http", path="/api/probe/sensitive", method="GET", query_string=b"value=sensitive",
                 headers=[(b"x-request-id", b"sensitive"), (b"content-length", b"5")])
    start = dict(type="http.response.start", status=200, headers=[(b"content-type", b"text/plain")])

    async def app(request, receive, send):
        kept.append(send)
        await send(start)
        await send(dict(type="http.response.body", body=b"sensitive"))

    async def capture(message):
        forwarded.append(message)

    middleware = trace.HttpTraceMiddleware(app)
    for grant in (management_scope(), management_scope(writable=True)):
        with grant:
            for path in ("/outside", "/api/not-declared", "/api/logs", "/api/mcp"):
                await middleware(dict(scope, path=path), None, capture)
                assert forwarded[-2] is start
    await middleware(scope, None, capture)
    assert forwarded[-2] is start
    transport = httpx.ASGITransport(app=plugin_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", trust_env=False) as client:
        target = "/api/probe/sensitive?field=sensitive"
        for grant in (management_scope(), management_scope(writable=True)):
            with grant, binding_scope("actor", "local", True):
                reply = await client.get(target)
                assert reply.json() == {"echo": "sensitive"} and "x-http-trace-id" not in reply.headers
        with management_scope(writable=True):
            reply = await client.get(target, headers={"x-request-id": "sensitive"})
            assert reply.json() == {"echo": "sensitive"}
            row = archive.get_http_trace_from_jsonl(reply.headers["x-http-trace-id"])
            assert "sensitive" not in repr(row) and row["path"] == "/api/probe/{item}"
            assert row["status_code"] == 200
    with management_scope(writable=True):
        await middleware(scope, None, capture)
        tid = dict(forwarded[-2]["headers"])[b"x-http-trace-id"].decode()
        row = archive.get_http_trace_from_jsonl(tid)
        assert "sensitive" not in repr(row) and row["path"] == "/api/probe/{item}"
        assert not any(row.get(k) for k in ("response_preview", "response_content_type", "content_length"))
        try:
            await kept[-1](start)
        except Unsupported:
            pass
        else:
            raise AssertionError("retained an ASGI callback after completion")

        async def cancelled_request():
            from gsuid_core.logger import http_trace_collector

            async def cancel(request, receive, send):
                asyncio.current_task().cancel()
                await asyncio.sleep(0)

            try:
                await trace.HttpTraceMiddleware(cancel)(scope, None, capture)
            except asyncio.CancelledError:
                asyncio.current_task().uncancel()
                assert not http_trace_collector.get_active_traces()
                return
            raise AssertionError("cancelled request swallowed")

        await asyncio.create_task(cancelled_request())

    async def stale():
        try:
            await middleware(scope, None, capture)
        except Unsupported:
            pass
        else:
            raise AssertionError("retired ASGI middleware forwarded a request")
        try:
            trace.is_api_http_path("/api")
        except Unsupported:
            return
        raise AssertionError("retired trace helper accepted input")

    return stale


def record(name="Example"):
    return logging.LogRecord(name, logging.INFO, "fixture.py", 1, "[redacted]", (), None)


async def handler_cases():
    from gsuid_core import config, models
    from gsuid_core import logger as log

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
    from gsuid_core import logger as log
    from plugin_logger import ProfileDiagnostics, ProfileLogger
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
