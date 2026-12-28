"""Offline command and HTTP trace metadata contract against the pinned core."""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import date
from hashlib import sha256
from pathlib import Path

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

PROBE = "tests/contracts/config/trace_metadata_contract.py"
_METHODS = "start_trace get_active_traces collect get_short_id get_trace_meta get_trace_logs finalize_trace reclaim_stale"
PROBES = (
    ("logger", PROBE, "DailyNamedFileHandler DailyNamedFileHandler.__init__ DailyNamedFileHandler.stream "
     "DailyNamedFileHandler.doRollover CollectLogHandler CollectLogHandler.emit save_error_report_processor "
     "handle_exception clean_log disable_file_handlers_for_worker TraceCollector.__init__ HttpTraceCollector.__init__ "
     "TraceLogEntry.level TraceLogEntry.timestamp TraceLogEntry.event HttpTraceLogEntry.timestamp "
     "HttpTraceLogEntry.level HttpTraceLogEntry.event HttpTraceLogEntry.plugin "
     "Event Message TraceContext HttpTraceContext HttpTraceDetail HttpTraceLogLine HttpTraceListItem core_config"),
    ("logger", "tests/contracts/config/core_config_log_contract.py", (
        "auto_exc_info_processor log_history log_history_chars log_seq log_to_history read_log "
        "clean_trace_collector LOG_HISTORY_MAXLEN LOG_HISTORY_MAX_CHARS SSE_KEEPALIVE_SEC "
        "LogRecord.level LogRecord.gevent LogRecord.timestamp LogRecord.plugin "
        "LogEntry.id LogEntry.时间 LogEntry.日志等级 LogEntry.内容 LogEntry.来源 get_all_log_path parse_history_logs_sync "
        "get_parse_logs HistoryLogData HistoryLogData.__init__ HistoryLogData.get_parse_logs"
    )),
    ("http_trace_middleware", PROBE, "norm_http_path is_api_http_path is_http_trace_excluded "
     "redact_query_string preview_response_body HttpTraceMiddleware HttpTraceMiddleware.__call__"),
    ("trace_archive", PROBE, "TRACE_JSONL_PATH COMMAND_TRACES_DIRNAME write_trace_meta get_trace_from_jsonl list_traces_from_jsonl "
     "count_traces_from_jsonl daily_trace_counts"),
    ("http_trace_archive", PROBE, "write_http_trace_meta get_http_trace_from_jsonl iter_http_list_items "
     "list_http_traces_from_jsonl count_http_traces_from_jsonl daily_http_trace_counts "
     "flush_http_trace_writes jsonl_record_to_detail"),
    ("logger", PROBE, "TraceCollector HttpTraceCollector TraceLogEntry HttpTraceLogEntry trace_collector "
     "http_trace_collector bind_trace_context clear_trace_context bind_http_trace_context "
     "clear_http_trace_context trace_collect_processor format_trace_id_processor"),
    ("logger.TraceCollector", PROBE, _METHODS),
    ("logger.HttpTraceCollector", PROBE, _METHODS + " memory_detail"),
)


def contexts(idx):
    from gsuid_core.models import HttpTraceContext, TraceContext

    tid = f"ab{idx:06x}-1234-4321-8888-0123456789ab"
    now = time.perf_counter()
    stamp = 1700000000.5 + idx
    return (
        TraceContext(tid, tid[:8], "diagnose", "", None, "", "", "Example", now, stamp),
        HttpTraceContext(tid, tid[:8], "GET", "/api/probe/{item}", "", None, None, now, stamp, 0, "", None),
    )


def common():
    from gsuid_core import http_trace_archive as http
    from gsuid_core import logger as log
    from gsuid_core import trace_archive as command

    result = {}
    today = date.today().isoformat()
    for idx in (3, 1, 2):
        ctx, request = contexts(idx)
        tid = ctx.trace_id
        command.write_trace_meta(tid, ctx, "running", 0)
        assert command.get_trace_from_jsonl(tid)["status"] == "running"
        http.write_http_trace_meta(request, "running", 0)
        assert http.get_http_trace_from_jsonl(tid) is None
        command.write_trace_meta(tid, ctx, "completed", idx, 130)
        http.write_http_trace_meta(request, "completed", idx, 80, 200, 0)
    http.write_http_trace_meta(request, "completed", 9, 89, 500, 2)
    http.flush_http_trace_writes()
    result["counts"] = [command.count_traces_from_jsonl(today), http.count_http_traces_from_jsonl(today)]
    assert result["counts"] == [3, 3]
    result["calendar"] = [command.daily_trace_counts(2), http.daily_http_trace_counts(2)]
    result["command"] = command.get_trace_from_jsonl(tid)
    directory = command.TRACE_JSONL_PATH
    assert isinstance(directory, Path) and directory.is_dir()
    assert directory.name == command.COMMAND_TRACES_DIRNAME
    result["directory"] = directory.name
    assert result["command"]["plugin"] == "Example"
    result["detail"] = http.jsonl_record_to_detail(http.get_http_trace_from_jsonl(tid), [])
    assert result["detail"]["status_code"] == 500
    result["command_list"] = command.list_traces_from_jsonl(today, limit=2)
    result["request_list"] = http.list_http_traces_from_jsonl()
    result["recent"] = list(http.iter_http_list_items())
    assert [i["trace_id"] for i in result["recent"]] == [contexts(i)[0].trace_id for i in (2, 1, 3)]
    assert [i["trace_id"] for i in result["command_list"]] == [contexts(i)[0].trace_id for i in (3, 2)]

    ctx, request = contexts(4)
    tid = ctx.trace_id
    for collector, meta, key in (
        (log.TraceCollector(max_traces=1), ctx, "trace_id"),
        (log.HttpTraceCollector(max_traces=1), request, "http_trace_id"),
    ):
        collector.start_trace(meta)
        collector.collect({key: tid, "level": "error"})
        collector.collect({key: tid, "level": "info"})
        assert collector.get_trace_meta(tid) == meta
        assert collector.get_short_id(tid) == tid[:8]
        result[key] = collector.get_active_traces()
        if key == "http_trace_id":
            result["memory"] = collector.memory_detail(tid)
        logs = [asdict(row) for row in collector.get_trace_logs(tid)]
        args = [tid] if key == "trace_id" else [tid, 503]
        assert [asdict(row) for row in collector.finalize_trace(*args)] == logs
        assert collector.get_short_id(tid) is None and not collector.get_active_traces()
        assert collector.finalize_trace(*args) is None
        result[key + "_logs"] = logs
        read = command.get_trace_from_jsonl if key == "trace_id" else http.get_http_trace_from_jsonl
        final = read(tid)
        assert final.pop("duration_ms") >= 0 and final["log_count"] == 2
        result[key + "_final"] = final
        stale = type(collector)(stale_running_sec=0)
        stale.start_trace(meta)
        assert stale.reclaim_stale() == 1
        # Evict a live oldest trace, then verify that its detached bucket is gone.
        newer = contexts(9)[int(key == "http_trace_id")]
        collector.start_trace(meta)
        collector.start_trace(newer)
        assert collector.get_trace_logs(tid) is None
        assert list(collector.get_active_traces()) == [newer.trace_id]
        collector.finalize_trace(newer.trace_id, *args[1:])

    ctx, request = contexts(5)
    tid = ctx.trace_id
    active = [log.trace_collector, log.http_trace_collector]
    active[0].start_trace(ctx)
    active[1].start_trace(request)
    result["running_calendar"] = http.daily_http_trace_counts(1)
    result["formatted"] = log.format_trace_id_processor(None, "info", {"trace_id": tid, "event": "probe"})
    assert result["formatted"]["event"] == f"[{tid[:8]}] probe"

    def counts():
        return [len(c.get_trace_logs(tid)) for c in active]

    before = counts()
    item = {"trace_id": tid, "http_trace_id": tid, "level": "info", "event": "sample", "plugin": "Example"}
    assert log.trace_collect_processor(None, "info", item) is item
    log.bind_trace_context(ctx)
    log.bind_http_trace_context(request)
    log.logger.info("probe")
    log.clear_trace_context()
    log.logger.info("probe")
    log.clear_http_trace_context()
    log.logger.info("probe")
    result["bind"] = [n - base for n, base in zip(counts(), before)]
    assert result["bind"] == [2, 3], result["bind"]
    active[0].finalize_trace(tid)
    active[1].finalize_trace(tid, 204)
    return result


def denied(operation, *args):
    from port_errors import Unsupported

    try:
        operation(*args)
    except Unsupported:
        return
    raise AssertionError("trace privilege was extended")


def install(data, source):
    from plugin_runtime import PluginRuntime
    from sayu_compat import install as install_api

    install_api("Example", "ex", data, source_root=source, runtime_mode="package")
    runtime = PluginRuntime(data)
    runtime.install(source, "Example")
    from gsuid_core.app_life import app
    from gsuid_core.sv import SV

    @SV("DiagnosticProbe").on_command("diagnose")
    async def operation(bot, event):
        raise AssertionError

    @app.get("/api/probe/{item}")
    async def probe(item: str):
        return {"echo": item}

    return runtime


def check_links(data, shard, command, tid):
    index = shard.with_name("index.jsonl")
    before = shard.read_bytes(), index.read_bytes()
    other = data / "private-fixture"
    other.hardlink_to(shard)
    try:
        denied(command.get_trace_from_jsonl, tid)
        denied(command.write_trace_meta, tid, contexts(6)[0], "completed", 1)
        assert (other.read_bytes(), index.read_bytes()) == before
    finally:
        other.unlink()

    directory = data / "foreign-fixture"
    directory.mkdir()
    redirect = shard.parent.parent / "2002-01-02"
    if os.name == "nt":
        from _winapi import CreateJunction

        CreateJunction(str(directory), str(redirect))
    else:
        redirect.symlink_to(directory, target_is_directory=True)
    try:
        denied(command.get_trace_from_jsonl, tid, redirect.name)
        denied(command.list_traces_from_jsonl, redirect.name)
    finally:
        if os.name == "nt":
            redirect.rmdir()
        else:
            redirect.unlink()


async def restrictions(runtime, data, source, links):
    from gsuid_core import day_jsonl_store as day
    from gsuid_core import http_trace_archive as http
    from gsuid_core import logger as log
    from gsuid_core import trace_archive as command
    from plugin_bindings import binding_scope
    from service_settings import management_scope

    from contracts.config.trace_checks import (
        check_middleware_boundaries,
        handler_boundaries,
    )

    ctx, req = contexts(6)
    tid = ctx.trace_id
    trace_root, = (data / "managed_traces").iterdir()
    stale_middleware = await check_middleware_boundaries()
    handler_boundaries(denied, links)
    for manager in (nullcontext(), management_scope(), binding_scope("actor", "local", True)):
        with manager:
            denied(log.TraceCollector)
            denied(getattr, command, "TRACE_JSONL_PATH")
            denied(command.list_traces_from_jsonl)
            denied(http.get_http_trace_from_jsonl, tid)
            denied(http.write_http_trace_meta, req, "completed", 0)

    with management_scope(writable=True):
        assert command.TRACE_JSONL_PATH == trace_root / "traces"
        original_name = command.COMMAND_TRACES_DIRNAME
        try:
            command.COMMAND_TRACES_DIRNAME = str(data / "elsewhere")
            denied(getattr, command, "TRACE_JSONL_PATH")
            assert not (data / "elsewhere").exists()
        finally:
            command.COMMAND_TRACES_DIRNAME = original_name
        denied(command.get_trace_logs_from_daily_log, tid)
        denied(http.get_http_trace_logs_from_daily_log, tid)
        denied(http.jsonl_record_to_detail, http.get_http_trace_from_jsonl(contexts(1)[0].trace_id),
               [{"event": "sensitive"}])
        denied(day.load_day_records, trace_root / "traces")
        denied(command.write_trace_meta, contexts(8)[0].trace_id, ctx, "completed", 0)
        denied(command.write_trace_meta, tid, ctx, "completed", "sensitive")
        for key in ("trace_id", "short_id", "user_id", "session_id", "group_id", "command", "plugin", "bot_id"):
            denied(log.trace_collector.start_trace, replace(ctx, **{key: "sensitive"}))
        for key in ("user_id", "user_name", "client_ip", "client_request_id", "query_redacted",
                    "response_content_type", "response_preview", "path", "method"):
            denied(http.write_http_trace_meta, replace(req, **{key: "sensitive"}), "completed", 0)
        assert command.get_trace_from_jsonl(tid) is None and http.get_http_trace_from_jsonl(tid) is None
        collector = log.TraceCollector()
        collector.start_trace(ctx)
        ctx.command = "sensitive"
        collector.get_trace_meta(tid).session_id = "sensitive"
        denied(collector.collect, {"trace_id": tid, "level": "info", "event": "sensitive"})
        assert collector.get_trace_logs(tid) == []
        with binding_scope("actor", "local", True):
            denied(collector.get_trace_meta, tid)
            denied(http.list_http_traces_from_jsonl)
        iterator = http.iter_http_list_items()
        next(iterator)

        async def other():
            denied(collector.get_active_traces)
            assert not log.trace_collector.get_active_traces()

        async def expired():
            denied(command.list_traces_from_jsonl)
            denied(http.write_http_trace_meta, req, "completed", 0)

        async def cancelled():
            asyncio.current_task().cancel()
            http.write_http_trace_meta(req, "completed", 0)
            raise AssertionError

        await asyncio.create_task(other())
        try:
            await asyncio.create_task(cancelled())
        except asyncio.CancelledError:
            pass
        assert http.get_http_trace_from_jsonl(tid) is None
        collector.finalize_trace(tid)
        assert command.get_trace_from_jsonl(tid)["session_id"] == ""
        log.http_trace_collector.start_trace(req)
        log.bind_http_trace_context(req)
        item = {"http_trace_id": tid, "event": "sensitive", "level": "info", "detail": "sensitive"}
        denied(log.trace_collect_processor, None, "info", dict(item, plugin="Other"))
        assert log.trace_collect_processor(None, "info", item) is item
        assert len(log.http_trace_collector.get_trace_logs(tid)) == 1
        log.logger.error("sensitive", detail="sensitive")
        log.clear_http_trace_context()
        detail = log.http_trace_collector.memory_detail(tid)
        assert detail["error_count"] == 1 and "sensitive" not in repr(detail)
        log.http_trace_collector.finalize_trace(tid, 500)
        expired_task = asyncio.create_task(expired())

    await expired_task
    with management_scope(writable=True):
        denied(next, iterator)
        denied(collector.get_active_traces)
        shard = trace_root / "traces" / date.today().isoformat() / "ab.jsonl"
        assert all(b"sensitive" not in p.read_bytes() for p in trace_root.rglob("*.jsonl"))
        before = shard.read_bytes()
        with shard.open("a", encoding="utf8") as handle:
            handle.write(json.dumps(dict(command.get_trace_from_jsonl(tid), user_id="sensitive")) + "\n")
        denied(command.get_trace_from_jsonl, tid)
        shard.write_bytes(before)
        if links:
            check_links(data, shard, command, tid)
        suspended = http.iter_http_list_items()
        next(suspended)
        await runtime.stop()
        await stale_middleware()
        denied(log.disable_file_handlers_for_worker)
        denied(log.DailyNamedFileHandler, log.LOG_PATH)
        denied(log.save_error_report_processor, None, "error", {})
        from port_errors import Unsupported
        try:
            await log.clean_log()
        except Unsupported:
            pass
        else:
            raise AssertionError("retired cleanup accepted")
        denied(next, suspended)
        denied(getattr, command, "TRACE_JSONL_PATH")
        denied(command.get_trace_from_jsonl, tid)
        denied(log.TraceCollector)
    fresh = install(data, source)
    try:
        from gsuid_core import trace_archive as reopened

        with management_scope(writable=True):
            denied(command.get_trace_from_jsonl, tid)
            denied(http.write_http_trace_meta, req, "completed", 0)
            assert reopened.get_trace_from_jsonl(tid)["command"] == "diagnose"
    finally:
        await fresh.stop()


async def observe(worker, links):
    from contracts.config.trace_checks import handler_cases, middleware_checks
    from contracts.support.native_contract import offline

    sys.addaudithook(offline)
    work = Path.cwd()
    sys.path.insert(0, str(worker or work))
    if worker:
        from service_settings import management_scope

        data = work / "data"
        source = work / "source"
        plugin = source / "Example"
        plugin.mkdir(parents=True)
        (plugin / "__init__.py").touch()
        runtime = install(data, source)
        try:
            with management_scope(writable=True):
                result = common()
                result["middleware"] = await middleware_checks()
                result["handlers"] = await handler_cases()
            await restrictions(runtime, data, source, links)
        finally:
            if not runtime.web.retired:
                await runtime.stop()
        return result
    from gsuid_core.day_jsonl_store import drain_day_jsonl_writes

    try:
        result = common()
        result["middleware"] = await middleware_checks()
        result["handlers"] = await handler_cases()
        return result
    finally:
        drain_day_jsonl_writes()


def main():
    from contracts.support.reference import COMMIT, REFERENCE, copy_reference

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--worker-sha256", required=True)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--links", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--side", choices=("loader", "native"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    worker = args.worker.resolve()
    if sha256(worker.read_bytes()).hexdigest() != args.worker_sha256:
        parser.error("worker hash mismatch")
    if args.side:
        result = asyncio.run(observe(worker if args.side == "loader" else None, args.links))
    else:
        result = dict(reference=COMMIT, worker_sha256=args.worker_sha256, links=args.links)
        with tempfile.TemporaryDirectory() as tmp:
            for side in ("native", "loader"):
                work = Path(tmp) / side
                work.mkdir()
                if side == "native":
                    result.update(copy_reference(args.reference.resolve(), work))
                output = work / "result.json"
                python = sys.executable if side == "native" else str(args.loader_python.resolve())
                subprocess.run([python, "-IB", "-X", "utf8", __file__, "--side", side,
                                *(["--links"] if args.links else []),
                                "--worker", str(worker), "--worker-sha256", args.worker_sha256,
                                "--output", str(output)], cwd=work, timeout=120, check=True,
                               env={**os.environ, "HOME": str(work), "USERPROFILE": str(work)})
                result[side] = json.loads(output.read_bytes())
        for field, native in result["native"].items():
            assert result["loader"][field] == native, field
        assert result["native"] == result["loader"]
    args.output.write_text(json.dumps(result, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
