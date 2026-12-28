"""Bind SDK wire helpers to a plugin-supplied channel and the current media store."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


_DIGESTS = {
    "supervisor_catalog": "6c648100e7c444532dc5a17386986afb0269c811fcc94f69ef43040514146864",
    "worker_proxies": "71f635b1edd933fb7c4dba089e7ed84768f293cb6ad74c7f9d287663c469914d",
    "worker_shim": "771f0342e2149357777f5be1a1cfdc26c95e988b171ea346e7008eb1a1566751",
    "worker_ai_shim": "b3746b99822a9855cfd8c85cccd0ac4f0645ae0ef9d318e463111389497ceffb",
    "spool": "820c1b9257ad19234f17b61e17a084060fc3070a0e68b397bb612054c57cf950",
    "rm_rpc_host": "98326454402d7a8bda0f1c0c2ea9326554a8f90faa25ce87dd569b350a52e9e5",
}
_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
_CLIENT = {
    "WorkerRuntimeState": "self",
    "WorkerRmProxy": "self",
    "WorkerBotProxy": "self._runtime",
    "_WorkerLowLevelBotProxy": "self._runtime",
    "ActiveBotProxyMap": "self._runtime",
    "WorkerGsLoggerProxy": "self._runtime",
}


def _source(name):
    return ast.parse(verified_source(
        REFERENCE, f"gsuid_core/runtime_bridge/{name}.py", _DIGESTS[name], commit=COMMIT,
    ))


def _before(node, source):
    start = int(ast.get_docstring(node) is not None)
    node.body[start:start] = ast.parse(source).body


def _guards(tree):
    # Captured methods and callbacks must not outlive their installed module.
    for node in tree.body:
        if isinstance(node, _FUNCTION) and not node.name.startswith("_"):
            _before(node, "_ports.check()")
        if not isinstance(node, ast.ClassDef) or node.name not in _CLIENT:
            continue
        for method in node.body:
            if not isinstance(method, _FUNCTION):
                continue
            if method.name == "__init__":
                if _CLIENT[node.name] == "self":
                    _before(method, """
plugin_name = _ports.owner(plugin_name)
spool_dir = _ports.bind(self, plugin_name, spool_dir)
""")
                else:
                    at = next(i for i, stmt in enumerate(method.body)
                              if ast.unparse(stmt) == "self._runtime = runtime")
                    method.body[at:at] = ast.parse("_ports.require(runtime)").body
            elif not method.name.startswith("_"):
                _before(method, f"_ports.require({_CLIENT[node.name]})")
    for node in ast.walk(tree):
        if isinstance(node, ast.Await):
            node.value = ast.Call(ast.parse("_ports.resume", mode="eval").body, [node.value], [])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if ast.unparse(node.func) == "asyncio.to_thread":
                node.func = ast.parse("_ports.run_io", mode="eval").body
            elif ast.unparse(node.func) == "loop.create_task":
                node.func = ast.parse("_ports.spawn", mode="eval").body
                node.args.insert(0, ast.Name(id="loop"))
        elif isinstance(node, ast.FunctionDef) and node.name in {"_kick", "_spawn"}:
            _before(node, "if _ports.retired: return")


def _proxies(tree):
    # A YGL generation can serve several users. A plugin setting an implicit
    # channel in one delivery cannot make it the next delivery's default.
    for node in tree.body:
        if getattr(node, "name", "") == "set_active_worker_runtime":
            node.body = ast.parse("""
if runtime is not None:
    _ports.require(runtime)
_active.set(runtime)
""").body
        elif isinstance(node, ast.AnnAssign) and ast.unparse(node.target) == "_ACTIVE_WORKER_RUNTIME":
            tree.body[tree.body.index(node)] = ast.parse(
                "_active = contextvars.ContextVar('worker_runtime', default=None)"
            ).body[0]
        elif isinstance(node, ast.ClassDef) and node.name == "WorkerBotProxy":
            init = next(m for m in node.body if getattr(m, "name", "") == "__init__")
            _before(init, "_ACTIVE_WORKER_RUNTIME = _active.get()")


def _worker_state(state):
    # The public flush is bound to its caller. Only the state's own background
    # timer may drain already-enqueued records without an active invocation.
    flush = next(n for n in state.body if getattr(n, "name", "") == "flush_logs")
    flush.name = "_flush_queued_logs"
    _before(flush, "_ports.check()")
    for node in ast.walk(state):
        if not isinstance(node, ast.Call):
            continue
        if ast.unparse(node.func) == "self.flush_logs":
            node.func.attr = flush.name
        elif ast.unparse(node.func) == "IpcWorkerBackend":
            node.args[:0] = [ast.Name(id="self", ctx=ast.Load()), node.func]
            node.func = ast.parse("_ports.backend", mode="eval").body
        elif ast.unparse(node.func) == "loop.call_soon_threadsafe":
            node.keywords.append(ast.keyword(arg="context", value=ast.parse("contextvars.Context()", mode="eval").body))
    state.body.extend(ast.parse("""
async def flush_logs(self) -> None:
    await self._flush_queued_logs()
""").body)


def _shim(tree):
    # The process bootstrap replaces sys.meta_path, the security manager, the
    # bot and the global service graph. YGL owns that lifecycle. Only translate
    # the standalone channel and catalog, including its native DTO converters.
    excluded = {"install_worker_shims", "_HasHeadersProtocol", "_HasScopeProtocol"}
    tree.body[:] = [
        node for node in tree.body if getattr(node, "name", None) not in excluded and
        not (isinstance(node, ast.ImportFrom) and node.module in {
            "gsuid_core.runtime_bridge.proxy_auth", "gsuid_core.runtime_bridge.worker_ai_shim",
            "gsuid_core.runtime_bridge.caller_resolve",
        })
    ]
    _worker_state(next(n for n in tree.body if getattr(n, "name", "") == "WorkerRuntimeState"))
    tree.body.extend(ast.parse("import contextvars").body)
    public = next(n for n in tree.body if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "__all__")
    public.value.elts[:] = [n for n in public.value.elts if n.value not in excluded]
    tree.body.extend(ast.parse("from gscore_sdk.wire.catalog import EntitySpec, ImageEntitySpec").body)
    for node in _source("worker_ai_shim").body:
        if getattr(node, "name", None) in ("convert_entities", "convert_image_entities"):
            node.name = "_" + node.name
            tree.body.append(node)


def _spool(tree):
    for node in tree.body:
        name = getattr(node, "name", "")
        if name == "get_ipc_spool_dir":
            node.body = ast.parse("return _ports.spool()").body
        elif name == "write_spool_blob_sync":
            _before(node, "spool_dir = _ports.check_blob(spool_dir, plugin_name)")
        elif name in {"read_and_unlink_spool_blob_sync", "unlink_spool_blob_sync"}:
            _before(node, "spool_dir = _ports.check_blob(spool_dir, plugin_name, ref)")
        elif name == "cleanup_worker_spool_sync":
            _before(node, "_ports.check_blob(None, plugin_name)")


def _rpc(tree):
    # Only the broker can fetch network media. No direct resolver, HTTP client,
    # plugin installer or ability to pick a different authenticated principal.
    tree.body[:] = [
        node for node in tree.body if not (isinstance(node, ast.Import) and node.names[0].name in {"socket", "httpx"})
        and not (isinstance(node, ast.ImportFrom) and node.module in {
            "gsuid_core.utils.plugins_update.api", "gsuid_core.utils.path_safety",
        })
    ]
    for node in tree.body:
        name = getattr(node, "name", "")
        if name == "_validate_local_rm_path_sync":
            node.body = ast.parse("_ports.check_path(plugin_name, raw_path)").body
        elif name == "_validate_public_http_url":
            node.body = ast.parse("_ports.validate_url(url)").body
        elif name == "_fetch_validated_public_url":
            node.body = ast.parse("return await _ports.fetch(url)").body
        elif name == "handle_rm_async_rpc":
            _before(node, "plugin_name = _ports.owner(plugin_name)")
            pin = next(n for n in ast.walk(node) if isinstance(n, ast.If)
                       and ast.unparse(n.test) == "req.op == 'pin'")
            pin.body.insert(-2, ast.parse("RM._store.check_write(req.resource_id)").body[0])
        elif name == "handle_rm_batch_flush_rpc":
            _before(node, "authenticated_plugin = _ports.owner(authenticated_plugin)")
            attempt = next(n for n in node.body if isinstance(n, ast.Try))
            publish = next(i for i, n in enumerate(attempt.body)
                           if isinstance(n, ast.For) and ast.unparse(n.iter) == "staged")
            attempt.body[publish:publish] = ast.parse(
                "_ports.prepare_batch(RM._store, _RM_OWNERS, staged, _MAX_OWNER_ENTRIES)"
            ).body
        elif name == "_record_rm_owner":
            # Eviction must not remove handles hidden by a delivery filter.
            for expr in ast.walk(node):
                if isinstance(expr, ast.Compare) and ast.unparse(expr) == "k not in RM._store":
                    expr.comparators[0] = ast.parse("RM._store.owners", mode="eval").body


def _segments(tree):
    # Wire decoding is shared with the AI catalog. Process records, dispatch
    # and module mounting remain in YGL's lifecycle.
    names = {"as_target_type", "decode_button_options", "decode_one_segment", "decode_outbound_segments"}
    selected = [n for n in tree.body if getattr(n, "name", "") in names]
    if len(selected) != len(names):
        raise ValueError("worker segment API changed")
    tree.body = ast.parse("""
from __future__ import annotations
import base64, json, msgspec
from typing import Dict, List, Literal, Optional, Set
from gscore_sdk.wire.rpc_frames import IpcBlobRef
from gscore_sdk.wire.messages import Button, ButtonType, Message
from gsuid_core.runtime_bridge.spool import read_and_unlink_spool_blob
""").body
    for node in selected:
        if "segment" in node.name:
            _before(node, "plugin_name = _ports.owner(plugin_name)")
        tree.body.append(node)


def verified_worker_ports():
    files = {}
    for name, bind in (
        ("supervisor_catalog", _segments), ("worker_proxies", _proxies), ("worker_shim", _shim), ("spool", _spool), ("rm_rpc_host", _rpc),
    ):
        tree = _source(name)
        bind(tree)
        _guards(tree)
        start = int(ast.get_docstring(tree) is not None) + 1
        tree.body[start:start] = ast.parse("from gsuid_core.runtime_bridge import _ports").body
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        rendered = notice + ast.unparse(tree) + "\n"
        path = f"runtime_views/{name}.py"
        compile(rendered, path, "exec")
        files[path] = rendered.encode()
    from sayu_build.db_ports import verified_db_ports

    files.update(verified_db_ports())
    return files
