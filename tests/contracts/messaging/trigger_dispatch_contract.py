"""Run one fixture against the pinned queue construction and a packaged Loader."""

import argparse
import ast
import asyncio
from contextlib import chdir
from copy import deepcopy
from dataclasses import dataclass
from functools import wraps
from hashlib import sha256
from heapq import heappush
from pathlib import Path
import sys
import tempfile
import time
from types import ModuleType, SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import REFERENCE  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402

NAME = "DispatchProbe"
FIXTURE = Path(__file__).resolve().parents[3] / "tests/trigger_fixture" / NAME / "__init__.py"
DIGESTS = {
    "trigger": "8ddfbd81a7ea6e99f4a9e266cb8831478cdae749f309a4b2a57cde45442eac4d",
    "trigger_index": "f92aaddc14e7cd591d5314c7eeaefb64aabb2e496b91a4baa2d56def33277a69",
    "sv": "078f8bf80ea5aa8abed43745255573c9295552d70fa5386dad4a1f9023a12c89",
    "handler": "462c096168d9e51b79b10380f21f0349f6e7adae0045ea155e31b63c76a0827f",
    "models": "a1e8d97fddb795fca5b94039eb24dfe81141e87a64c28ed629b7588387075346",
}


def pinned(name):
    path = REFERENCE / "gsuid_core" / (name + ".py")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != DIGESTS[name]:
        raise ValueError("changed trigger reference")
    return ast.parse(raw).body


def ignore(*args, **kwargs):
    pass


def queued_input(event, is_command):
    return is_command, event.command, event.text, event.regex_group, event.regex_dict, event.user_pm


class Capture:
    def __init__(self, ws, event, is_command=False):
        ws.enqueued.append(queued_input(event, is_command))
        self.ev = event
        self.ws = ws
        self.session_id = event.session_id
        self.mutiply_tag = False

    def release_waiters(self):
        self.ws.released.append(self)

    async def send(self, label):
        self.ws.messages.append(label)


async def count_data(event, trigger):
    pass


def oracle(path):
    """Keep the original matching, permission checks, event copies and enqueue order.

    The fixture supplies isolated settings and an in-memory queue. The server,
    authentication, AI, bookkeeping and background tasks are never started.
    """
    from gsuid_core.config import plugins_sample

    # Caller discovery must step over the SV frame to reach the plugin file.
    api = ModuleType("gsuid_core.sv")
    ns = vars(api)
    ns.update(
        plugins_sample=deepcopy(plugins_sample),
        core_config=SimpleNamespace(get_config=lambda key: {}),
        plugin_config_store=SimpleNamespace(get_all=dict, mark_dirty=ignore),
        Bot=Capture, dataclass=dataclass, TraceContext=SimpleNamespace, uuid4=uuid4, time=time,
        t=ignore, logger=SimpleNamespace(trace=ignore, info=ignore, warning=ignore, exception=ignore, error=ignore),
        count_data=count_data, get_history_manager=lambda: SimpleNamespace(mark_command_hit=ignore),
        enable_ai=False,
    )
    for name in ("trigger", "sv", "trigger_index"):
        declarations = [node for node in pinned(name) if not getattr(node, "module", "").startswith("gsuid_core")]
        exec(compile(ast.Module(declarations, []), name + ".py", "exec"), ns)
    tasks = ast.parse("from __future__ import annotations")
    tasks.body.append(next(node for node in pinned("models") if getattr(node, "name", "") == "TaskContext"))
    with patch.dict(sys.modules, {api.__name__: api}):
        exec(compile(tasks, "models.py", "exec"), ns)
    native_modify = api.modify_func

    def observe_registration(func):
        native_callback = native_modify(func)

        @wraps(native_callback)
        async def observed(bot, event):
            bot.ws.registered.append(bot)
            return await native_callback(bot, event)

        return observed

    api.modify_func = observe_registration
    plugin = ModuleType("fixture")
    with patch.dict(sys.modules, {"gsuid_core.sv": api}):
        exec(compile(path.read_bytes(), str(path), "exec"), vars(plugin))
    assert all(service.self_plugin_name == NAME for service in api.SL.lst.values())

    handler = {node.name: node for node in pinned("handler") if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    normal = handler["handle_event"].body
    offset = next(i for i, n in enumerate(normal) if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "is_start")
    normal = normal[offset:]
    assert ast.unparse(normal[-1].test) == "len(command_triggers) >= 1"
    normal[-1].orelse = []
    meta = handler["handle_meta_event"].body
    offset = next(i for i, n in enumerate(meta) if isinstance(n, ast.AnnAssign) and n.target.id == "matched")
    template = ast.parse("""
from __future__ import annotations
async def enqueue(ws, event, _command_start, black_list, shield_list):
    user_pm, msg, inbound_record, is_http = event.user_pm, event, None, False
    if event.meta_event_type is not None:
        if event.user_id in black_list or event.group_id in black_list:
            return
    else:
        pass
""")
    branch = template.body[-1].body[-1]
    branch.body.extend(meta[offset:])
    branch.orelse = normal
    template.body.insert(1, handler["_sv_authorized"])
    exec(compile(template, "handler.py", "exec"), ns)

    async def observe(event, starts, blocked, shield):
        ws = SimpleNamespace(queue=asyncio.PriorityQueue(), enqueued=[], messages=[], released=[], registered=[])
        plugin.observed.clear()
        await api.enqueue(ws, deepcopy(event), starts, blocked, shield)
        while not ws.queue.empty():
            await ws.queue.get_nowait().coro
            ws.queue.task_done()
        # Plugins can replace Trigger.func directly after registration. Only
        # decorator-wrapped callbacks run the native modify_func finally.
        assert ws.released == ws.registered
        return ws.enqueued, plugin.observed.copy(), ws.messages

    return observe


def frames():
    from gsuid_core.models import Event

    cases = [
        ("switch", {}), ("switch", {}), ("read", {}), ("ppread", {}), ("! read 3", {}),
        ("p图 A", {}), ("read stop", {}), ("#pread", {}), ("no-prefix", {}),
        ("read", {"user_type": "direct", "group_id": None}),
        ("read", {"user_id": "denied"}), ("read", {"bot_self_id": "muted"}),
        ("read", {"user_id": "blocked"}), ("read", {"user_id": "global"}),
        ("read", {"bot_self_id": "other"}), ("read", {"user_id": "other", "group_id": "outside"}),
        ("read", {"at": "shield-123"}), ("read", {"file": "data", "file_name": "menu.json"}),
        ("", {"file": "data", "file_name": "only.json"}),
        ("raw", {"meta_event_type": "poke"}), ("raw", {"meta_event_type": "user_join_group"}),
    ]
    for i, (text, changes) in enumerate(cases):
        for pm, directed in ((2, True), (2, False), (6, True)):
            values = dict(user_id="reader", user_type="group", group_id="room", user_pm=pm, is_tome=directed,
                          bot_id="fixture", real_bot_id="fixture", bot_self_id="receiver", raw_text=text,
                          text=text, msg_id=str(i))
            yield Event(**{**values, **changes}), ["#", "#p"] if i in (7, 8) else []


async def run(worker, work):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_runtime import PluginRuntime
    from service_settings import management_scope

    source, data = work / "plugins", work / "data"
    path = source / NAME / "__init__.py"
    path.parent.mkdir(parents=True)
    path.write_bytes(FIXTURE.read_bytes())
    sayu_compat.install(NAME, "probe", data, source_root=source, runtime_mode="package")
    runtime = PluginRuntime(data)
    with management_scope(writable=True):
        await runtime.start(source, NAME)
    try:
        from gsuid_core import handler

        plugin = sys.modules[next(iter(runtime.modules))]
        compare = oracle(path)
        blocked, shield = ["global"], ["shield-"]
        with management_scope(writable=True):
            assert handler.sp_config.set_config("BlackList", blocked)
            assert handler.sp_config.set_config("ShieldQQBot", shield)
        count = 0
        for event, starts in frames():
            handler._command_start = starts
            expected = await compare(event, starts, blocked, shield)
            plugin.observed.clear()
            enqueued = []

            def observe_push(queue, item):
                enqueued.append(queued_input(item.event, item.command))
                heappush(queue, item)

            with patch("sayu_api.dispatch.heappush", observe_push):
                try:
                    parts = await sayu_compat.dispatch_event(event, mapped=True)
                except sayu_compat.NoMatch:
                    parts = []
            actual = enqueued, plugin.observed.copy(), [part["text"] for part in parts if "text" in part]
            assert actual == expected, (count, event.raw_text, expected, actual)
            count += 1
        print(f"Matched {count} fixture frames and callback sequences")
    finally:
        await runtime.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    args = parser.parse_args()
    worker = args.worker.resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.work.resolve()) as folder, chdir(folder):
        asyncio.run(run(worker, Path(folder)))
