"""Project the native SQL codecs and caller-supplied RPC client into a worker."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


def _codecs(tree):
    # No database path resolver, driver, write gate, transaction owner or server.
    end = next(i for i, n in enumerate(tree.body) if getattr(n, "name", None) == "decode_sql_rows")
    definitions = [n for n in tree.body[:end + 1] if isinstance(n, (ast.FunctionDef, ast.Assign))]
    tree.body = ast.parse("""
from __future__ import annotations
import base64, datetime, json, math, re, sqlite3, uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Dict, List, Optional, Sequence, Tuple, Union
from gscore_sdk.wire.rpc_frames import IPC_MAX_FRAME_BYTES
""").body + definitions


def _client(tree):
    tree.body = [n for n in tree.body if getattr(n, "name", "") != "install_worker_core_db_rpc"]
    for node in tree.body:
        name = getattr(node, "name", "")
        if name == "create_rpc_async_engine":
            # The engine can be retained and opened much later, including after
            # dispose(). Check ownership before constructing any new connection.
            creator = next(n for n in node.body if isinstance(n, ast.AsyncFunctionDef))
            creator.body[:0] = ast.parse("_ports.require_client(_async_creator)").body
            node.body.insert(node.body.index(creator) + 1, ast.parse("_ports.bind_client(_async_creator)").body[0])
            result = node.body[-1]
            result.value = ast.Call(ast.Name("_DeliveryEngine"), [ast.Attribute(result.value, "sync_engine")], [])
        elif name == "set_db_rpc_write_context":
            node.body = ast.parse("""
return _WRITE_CTX_VAR.set(((_current_task_or_none(), _ports.partition()), force_write, budget_s))
""").body
        elif name == "_current_write_ctx":
            node.body = ast.parse("""
val = _WRITE_CTX_VAR.get()
if val is not None and val[0] == (_current_task_or_none(), _ports.partition()):
    return val[1], val[2]
return False, 10.0
""").body
        elif name in {"RpcAiosqliteConnection", "RpcAiosqliteCursor"}:
            cursor = name == "RpcAiosqliteCursor"
            for method in node.body:
                if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if method.name == "__init__":
                    guard = "_ports.require_client(conn)\n" if cursor else ""
                    guard += "_ports.bind_client(self)"
                else:
                    guard = "_ports.require_client(self)"
                    if method.name in {"cursor", "__await__", "_exec_sql"}:
                        guard += "\nif self._closed: raise sqlite3.ProgrammingError('closed connection')"
                    elif method.name == "close" and not cursor:
                        # The native close suppresses transport errors during
                        # rollback. Never send a later commit for that lease.
                        clear = ast.parse("self._tx_id = 0\nself._tx_started = False").body
                        method.body = [ast.Try(method.body, [], [], clear)]
                method.body[:0] = ast.parse(guard).body
            if not cursor:
                for call in ast.walk(node):
                    if isinstance(call, ast.Call) and ast.unparse(call.func) == "self._channel.request":
                        call.func = ast.parse("self._request", mode="eval").body
                node.body.extend(ast.parse("""
async def _request(self, *args, **kwargs):
    _ports.require_client(self)
    if getattr(self._channel, "closed", False):
        raise sqlite3.InterfaceError("closed RPC channel")
    closing = self._closed
    response = await self._channel.request(*args, **kwargs)
    _ports.require_client(self)
    if self._closed and not closing:
        raise sqlite3.ProgrammingError("closed connection")
    return response
""").body)
    # SQLAlchemy normally schedules __aexit__ in a child task. A child cannot
    # borrow a delivery's database client, even for rollback. Close in place.
    tree.body.extend(ast.parse("""
from sqlalchemy.ext.asyncio import AsyncConnection as _AsyncConnection

class _DeliveryConnection(_AsyncConnection):
    async def __aexit__(self, type_, value, traceback):
        await self.close()

class _DeliveryEngine(AsyncEngine):
    _connection_cls = _DeliveryConnection
""").body)


def verified_db_ports():
    files = {}
    for name, digest, project in (
        ("db_rpc_host", "9f31fa78cc214f6b753108a9c938ccf75237881596274aca9a7614e2b6ad49de", _codecs),
        ("db_rpc_worker", "859bad51ac11529d24a62274c21994e24f4637efbf81529345ebd1cdd131722c", _client),
    ):
        tree = ast.parse(verified_source(
            REFERENCE, f"gsuid_core/runtime_bridge/{name}.py", digest, commit=COMMIT,
        ))
        project(tree)
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
                node.body.insert(int(ast.get_docstring(node) is not None), ast.parse("_ports.check()").body[0])
        start = int(ast.get_docstring(tree) is not None) + 1
        tree.body[start:start] = ast.parse("from gsuid_core.runtime_bridge import _ports").body
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        rendered = notice + ast.unparse(tree) + "\n"
        path = f"runtime_views/{name}.py"
        compile(rendered, path, "exec")
        files[path] = rendered.encode()
    return files
