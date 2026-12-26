"""Run one fixture against the pinned queue construction and a packaged Loader."""

import argparse
import ast
import asyncio
from contextlib import chdir
from copy import deepcopy
from functools import wraps
from hashlib import sha256
from pathlib import Path
import sys
import tempfile
import time
from types import ModuleType, SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
from current_reference import REFERENCE  # noqa: E402
from native_contract import offline  # noqa: E402

NAME = "DispatchProbe"
FIXTURE = Path(__file__).resolve().parents[1] / "tests/trigger_fixture" / NAME / "__init__.py"
DIGESTS = {
    "trigger": "3daeefcb94df01db6106048d966948ace15269eba06713ebd8615801052dd192",
    "trigger_index": "f92aaddc14e7cd591d5314c7eeaefb64aabb2e496b91a4baa2d56def33277a69",
    "sv": "fe6470af72aa02119b1ddefe1b9e9bc77bd54a55af8b7e5536a2db211ef07ae1",
    "handler": "462c096168d9e51b79b10380f21f0349f6e7adae0045ea155e31b63c76a0827f",
}


def pinned(name):
    path = REFERENCE / "gsuid_core" / (name + ".py")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != DIGESTS[name]:
        raise ValueError("changed trigger reference")
    return ast.parse(raw).body


def ignore(*args, **kwargs):
    pass


class Capture:
    def __init__(self, ws, event, is_command=False):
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

    api = ModuleType("fixture_services")
    ns = vars(api)
    ns.update(
        plugins_sample=deepcopy(plugins_sample),
        core_config=SimpleNamespace(get_config=lambda key: {}),
        plugin_config_store=SimpleNamespace(get_all=dict, mark_dirty=ignore),
        Bot=Capture, TaskContext=SimpleNamespace, TraceContext=SimpleNamespace, uuid4=uuid4, time=time,
        t=ignore, logger=SimpleNamespace(trace=ignore, info=ignore, warning=ignore, exception=ignore, error=ignore),
        count_data=count_data, get_history_manager=lambda: SimpleNamespace(mark_command_hit=ignore),
        enable_ai=False,
    )
    for name in ("trigger", "sv", "trigger_index"):
        declarations = [node for node in pinned(name) if not getattr(node, "module", "").startswith("gsuid_core")]
        exec(compile(ast.Module(declarations, []), name + ".py", "exec"), ns)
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
        tasks = []
        ws = SimpleNamespace(queue=SimpleNamespace(put_nowait=tasks.append), messages=[], released=[], registered=[])
        plugin.observed.clear()
        await api.enqueue(ws, deepcopy(event), starts, blocked, shield)
        for task in tasks:
            await task.coro
        # Plugins can replace Trigger.func directly after registration. Only
        # decorator-wrapped callbacks run the native modify_func finally.
        assert ws.released == ws.registered
        return plugin.observed.copy(), ws.messages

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
            try:
                parts = await sayu_compat.dispatch_event(event, mapped=True)
            except sayu_compat.NoMatch:
                parts = []
            actual = plugin.observed.copy(), [part["text"] for part in parts if "text" in part]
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
