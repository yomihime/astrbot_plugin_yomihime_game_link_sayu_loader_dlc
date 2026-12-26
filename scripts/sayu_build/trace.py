"""Select the pinned trace formats and collector lifecycle without log sinks."""

import ast
from copy import deepcopy

from current_reference import COMMIT
from sayu_build.sign import verified_source


_SOURCES = {
    "trace_archive": "e52137df1247dc38edd3257e047e4a50c4156e1084eccb977360120553c33c05",
    "http_trace_archive": "bbbda90715dd948b67a88b78e2b46fe318099c4f3a93a3c7e13b04e39f0b3d0c",
    "http_trace_middleware": "c98b6fa6d4a923d41b2537f3f4a59b28b6237865661caf7c0455433395b039d2",
    "logger": "fb98b117af9a0693402218fcc9971c95cc428fa6feddf6560eeffa619faf1e82",
}


def _build(name, tree):
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
    source = notice + ast.unparse(tree) + "\n"
    compile(source, name, "exec")
    return source.encode()


def _day_store(tree):
    # Reuse the guarded native readers. The management archive has no queue,
    # cleanup entry point, executor, shutdown hook or access to ordinary RES.
    port = ast.parse(
        "from __future__ import annotations\n"
        "from gsuid_core.logger import _trace as _scope\n"
        "from gsuid_core.logger import logger\n"
        "from gsuid_core.i18n import t\n"
        "from gsuid_core.utils.path_safety import parse_iso_date\n"
        "from pathlib import Path\n"
        "from typing import Dict, Iterator, Optional\n"
        "from dataclasses import dataclass\n"
        "from datetime import date\n"
        "import json, time, threading\n"
        "def flush_day_jsonl_writes(timeout=2.0): _scope.check_active()"
    )
    for stmt in deepcopy(tree.body):
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            target = stmt.targets[0] if isinstance(stmt, ast.Assign) else stmt.target
            if target.id in {
                "_HEX", "INDEX_NAME", "COUNT_NAME", "_MAX_FULL_SCAN_BYTES", "_UNIQUE_PARSE_MAX_BYTES",
                "_GIL_YIELD_EVERY", "_GIL_YIELD_SEC", "_NEWLINE_CHUNK", "_REVERSE_CHUNK",
                "_LINE_COUNT_MEMO", "_LINE_COUNT_LOCK", "_MISSING_INDEX_WARNED",
            }:
                port.body.append(stmt)
        elif isinstance(stmt, ast.ClassDef) and stmt.name in {"_QueuedTrace", "_LineCountMemo"}:
            port.body.append(stmt)
        elif isinstance(stmt, ast.FunctionDef) and stmt.name in {
            "shard_key", "day_dir", "legacy_jsonl_path", "gil_pause", "parse_jsonl_line",
            "_flush_batch", "_trace_id_of", "ingest_jsonl_file", "_ingest_ids", "last_record_in_file",
            "shard_files", "_count_newlines_from", "count_jsonl_lines", "iter_jsonl_records_reversed",
            "_warn_missing_index", "iter_day_list_records", "_count_list_source", "load_day_records",
            "load_day_record", "_file_size", "_count_path", "_day_stamp", "_read_count_sidecar",
            "_write_count_sidecar", "count_day_records",
        }:
            if stmt.name == "parse_jsonl_line":
                stmt.body[-1] = ast.parse("return _scope.validate_row(record)").body[0]
            elif stmt.name == "_flush_batch":
                stmt.body[:0] = ast.parse("batch = [_scope.prepare(item) for item in batch]").body
            port.body.append(stmt)
    return port


def _archive(tree):
    internal = {}
    body = ast.parse(
        "from __future__ import annotations\n"
        "from gsuid_core.logger import _trace, TraceContext\n"
        "from port_errors import Unsupported"
    ).body
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom):
            if stmt.module in {"gsuid_core.logger", "__future__"}:
                continue
            if stmt.module == "gsuid_core.day_jsonl_store":
                stmt.module = "gsuid_core._trace_jsonl"
                stmt.names = [item for item in stmt.names if item.name != "enqueue_day_jsonl"]
                for alias in stmt.names:
                    alias.asname = internal[alias.name] = "_managed_" + alias.name
        if isinstance(stmt, ast.Assign) and stmt.targets[0].id == "TRACE_JSONL_PATH":
            # Late binding keeps module imports side-effect free. A caller may
            # only get the private anonymous command archive of its own profile.
            body.extend(ast.parse("""
def __getattr__(name):
    if name != "TRACE_JSONL_PATH":
        raise AttributeError(name)
    _trace.check_active()
    return _trace.directory(_trace.resources / COMMAND_TRACES_DIRNAME)
""").body)
            continue
        if isinstance(stmt, ast.FunctionDef):
            name = stmt.name
            if name == "_log_path":
                continue
            if name in {"_root", "_traces_root"}:
                root = "COMMAND_TRACES_DIRNAME" if name == "_root" else "HTTP_TRACES_DIRNAME"
                stmt.body = ast.parse(f"return _trace.resources / {root}").body
            if not name.startswith("_"):
                stmt.decorator_list.append(ast.parse("_trace.managed", mode="eval").body)
            if name.endswith("_from_daily_log"):
                stmt.body = ast.parse("raise Unsupported('daily log access is unavailable')").body
            if name in {"write_trace_meta", "write_http_trace_meta"}:
                call = stmt.body[-1].value
                if ast.unparse(call.func) != "enqueue_day_jsonl":
                    raise ValueError("unexpected native trace writer")
                call.func = ast.parse("_trace.append", mode="eval").body
            if name == "jsonl_record_to_detail":
                stmt.body[:0] = ast.parse(
                    "_trace.validate_row(record)\n"
                    "if logs: raise Unsupported('raw log attachment is unavailable')"
                ).body
            if name == "write_trace_meta":
                stmt.body[:0] = ast.parse(
                    "meta = _trace.metadata(meta, TraceContext)\n"
                    "_trace.metrics(status, log_count, duration_ms)\n"
                    "if trace_id != meta.trace_id: raise Unsupported('inconsistent trace identity')"
                ).body
            if name == "write_http_trace_meta":
                stmt.body[:0] = ast.parse(
                    "meta = _trace.metadata(meta, HttpTraceContext)\n"
                    "_trace.metrics(status, log_count, duration_ms, status_code, error_count)"
                ).body
        body.append(stmt)
    tree.body = body
    # Only the implementation of the management archive uses its restricted
    # reader. The public aliases refer to the ordinary guarded day store.
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in internal:
            node.id = internal[node.id]
    return tree


def _collector(cls):
    http = cls.name == "HttpTraceCollector"
    for fn in cls.body:
        if not isinstance(fn, ast.FunctionDef):
            continue
        if fn.name == "__init__":
            fn.body[:0] = ast.parse("self._owner = _trace.check_active()").body
        elif fn.name == "_warn_capacity":
            fn.body = fn.body[:-2] + ast.parse("logger.warning('trace capacity')").body
        elif not fn.name.startswith("_"):
            guard = "_trace.check_active(self._owner)"
            if fn.name == "start_trace":
                context = "HttpTraceContext" if http else "TraceContext"
                guard += f"\nctx = _trace.metadata(ctx, {context})"
                write, = (node for node in fn.body if isinstance(node, ast.Try))
                # No start/end event or structlog processors. Register in memory
                # only once the running marker was successfully accepted.
                retained = [node for node in fn.body if isinstance(node, ast.If)
                            or (isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Subscript))]
                fn.body = write.body + retained
            elif fn.name == "finalize_trace":
                archive, = (node for node in fn.body if isinstance(node, ast.Try))
                archive.body = archive.body[:2]
                archive.handlers = []
                fn.body = [node for node in fn.body if not (
                    isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "_slg"
                )]
            elif fn.name == "collect":
                guard += "\nevent_dict = _trace.event(event_dict)"
            elif fn.name in {"get_trace_logs", "get_trace_meta"}:
                result = fn.body[-1]
                result.value = ast.Call(ast.Name("deepcopy", ast.Load()), [result.value], [])
            fn.body[:0] = ast.parse(guard).body
    return cls


def _collectors(tree):
    port = ast.parse(
        "from __future__ import annotations\n"
        "from gsuid_core.logger import _trace, logger\n"
        "from gsuid_core.models import TraceContext, HttpTraceContext, HttpTraceDetail, "
        "HttpTraceListItem, HttpTraceLogLine\n"
        "from typing import Dict, List, Optional, Any\n"
        "from dataclasses import dataclass\n"
        "from copy import deepcopy\n"
        "import time\n"
        "_CORE_ORIGIN_LABEL = 'SayuCore'\n"
        "EventDict = Dict[str, Any]\n"
        "WrappedLogger = Any\n"
        "def _get_trace_collector(): return _trace.module.trace_collector\n"
        "def _get_http_trace_collector(): return _trace.module.http_trace_collector"
    )
    for stmt in tree.body:
        if isinstance(stmt, ast.AnnAssign) and stmt.target.id in {
            "_MAX_EVENT_LEN", "_MAX_TRACE_LOGS", "_HTTP_MAX_TRACE_LOGS", "_HTTP_MAX_EVENT_LEN", "_HTTP_ERROR_LEVELS"
        }:
            port.body.append(stmt)
        elif isinstance(stmt, ast.ClassDef) and stmt.name in {"TraceCollector", "HttpTraceCollector"}:
            port.body.append(_collector(stmt))
        elif isinstance(stmt, ast.ClassDef) and stmt.name in {"TraceLogEntry", "HttpTraceLogEntry"}:
            port.body.append(stmt)
        elif isinstance(stmt, ast.FunctionDef) and stmt.name in {"_http_error_count", "_is_windows_proactor_reset"}:
            port.body.append(stmt)
        elif isinstance(stmt, ast.AsyncFunctionDef) and stmt.name == "clean_log":
            # The pinned function is deprecated. It deliberately preserves
            # history, which now has bounded retention at insertion time.
            stmt.body[1:1] = ast.parse("_trace.check_generation()").body
            port.body.append(stmt)
        elif isinstance(stmt, ast.FunctionDef) and stmt.name in {"trace_collect_processor", "format_trace_id_processor"}:
            stmt.decorator_list.append(ast.parse("_trace.managed", mode="eval").body)
            if stmt.name == "trace_collect_processor":
                for node in ast.walk(stmt):
                    if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "collect":
                        node.args = [ast.parse("_trace.for_collection(event_dict)", mode="eval").body]
            port.body.append(stmt)
    return port


def _http_middleware(tree):
    # Keep native filters and explicit string helpers. The middleware never
    # passes an actual query, body, session or peer address to these helpers.
    port = ast.parse(
        "from __future__ import annotations\n"
        "import json, sys\n"
        "from urllib.parse import parse_qsl\n"
        "from gsuid_core.logger import _trace\n"
        "from gsuid_core.utils.secret_mask import mask_mapping, is_secret_key_name\n"
        "from plugin_log_http import build_middleware"
    )
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            port.body.append(stmt)
        elif isinstance(stmt, ast.FunctionDef) and stmt.name in {
            "norm_http_path", "is_api_http_path", "_runtime_mcp_path", "_matches_prefix",
            "_is_get_persona_media", "is_http_trace_excluded", "_truncate_query", "redact_query_string",
            "preview_response_body", "_with_trace_header", "_is_event_stream",
        }:
            if not stmt.name.startswith("_"):
                pos = int(ast.get_docstring(stmt) is not None)
                stmt.body[pos:pos] = ast.parse("_trace.check_generation()").body
            port.body.append(stmt)
    port.body.extend(ast.parse("HttpTraceMiddleware = build_middleware(sys.modules[__name__])").body)
    return port


def verified_traces(reference, guarded_store):
    ports = {"_trace_jsonl": _day_store(guarded_store)}
    for name, digest in _SOURCES.items():
        tree = ast.parse(verified_source(reference, f"gsuid_core/{name}.py", digest, commit=COMMIT))
        if name == "logger":
            ports["_trace_collectors"] = _collectors(tree)
        elif name == "http_trace_middleware":
            ports[name] = _http_middleware(tree)
        else:
            ports[name] = _archive(tree)
    return {f"lifecycle_ports/{name}.py": _build(name, tree) for name, tree in ports.items()}
