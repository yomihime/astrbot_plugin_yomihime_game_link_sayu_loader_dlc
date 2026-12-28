"""Compare a packaged adapter registry with GsServer using memory transports."""

import argparse
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import COMMIT, REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402


class LocalAdapter:
    def __init__(self):
        from starlette.websockets import WebSocketState

        self.application_state = WebSocketState.CONNECTED
        self.frames = []
        self.accepted = False
        self.closed = []
        self.on_close = None

    async def accept(self):
        self.accepted = True

    async def send_text(self, text):
        assert self.accepted and not self.closed
        self.frames.append(text)

    async def close(self, code):
        self.closed.append(code)
        if self.on_close:
            await self.on_close()


async def exercise(server, module, attach, detach):
    trace = []
    assert module.GsServer() is server
    assert not server.active_bot and not server.active_ws

    @server.on_bot_connect
    def connected():
        trace.append("stale")

    def replacement():
        trace.append("sync")

    replacement.__name__ = connected.__name__
    module.GsServer.on_bot_connect(replacement)

    @server.on_bot_connect
    async def async_hook():
        trace.append("async")

    key = "adapter-a"
    a, b = LocalAdapter(), LocalAdapter()
    bot = await attach(a, key)
    await attach(b, "adapter-b")
    assert isinstance(bot, module._Bot)
    assert module._Bot(_id="unattached").connection_state == "expired"
    assert bot.connection_state is module.BotConnectionState.CONNECTED
    assert bot.recall_capability_state == "probing"
    receipt = SimpleNamespace(type="recall_message_id", data={"echo": "unknown", "id": 41})
    control = [bot.resolve_recall(SimpleNamespace(content=parts))
               for parts in ([], [receipt], [receipt, receipt])]
    assert control == [False, True, False]
    event = asyncio.Event()
    bot.set_shutdown_event(event)
    assert bot._shutdown_event is event
    pending = asyncio.create_task(event.wait())
    bot._add_bg_task(pending)
    finished = asyncio.create_task(asyncio.sleep(0))
    bot._add_bg_task(finished)
    await finished
    assert finished not in bot.bg_tasks and pending in bot.bg_tasks
    assert bot.bot is a and bot.bot_id == key and bot.logger.bot is a
    await server.send("only-a", key)
    await server.send("unroutable", "missing")
    await server.broadcast("all")
    assert trace == ["sync", "async"] * 2
    assert [a.frames, b.frames] == [["only-a", "all"], ["all"]]
    result = {"bots": sorted(server.active_bot), "sockets": sorted(server.active_ws),
              "callbacks": trace.copy(), "frames": [a.frames, b.frames]}
    states = [bot.connection_state]
    await detach(key, a)
    assert pending.cancelled() and not bot.bg_tasks
    result.update(control=control, recall=bot.recall_capability_state, background_cancelled=pending.cancelled())
    assert a.closed == [1001] and key not in server.active_ws
    assert server.active_bot[key] is bot and bot.bot is None
    stamp = bot._disconnected_at
    await detach(key, a)
    assert stamp == bot._disconnected_at
    states.extend([bot.get_connection_state(stamp + 300), bot.get_connection_state(stamp + 301)])
    await server.send("disconnected", key)
    other = LocalAdapter()
    assert await attach(other, key) is bot
    assert bot.bot is other and bot.logger.bot is other
    states.append(bot.connection_state)
    await detach(key, a)
    assert server.active_ws[key] is other
    newer = LocalAdapter()
    other.on_close = lambda: attach(newer, key)
    await detach(key, other)
    assert server.active_ws[key] is newer and bot.bot is newer
    await server.send("replacement", key)
    assert newer.frames == ["replacement"] and not other.frames
    await detach(key, newer)
    bot._disconnected_at -= 301
    assert bot.connection_state == "expired"
    final = LocalAdapter()

    @server.on_bot_connect
    def failed():
        trace.append("sync-failure")
        raise ValueError("test callback")

    @server.on_bot_connect
    async def failed_async():
        trace.append("async-failure")
        raise ValueError("test async callback")

    fresh = await attach(final, key)
    assert fresh is not bot and fresh.bot is final
    assert set(trace[-4:]) == {"sync", "sync-failure", "async", "async-failure"}
    await detach(key, final)
    await detach("adapter-b", b)
    assert states == ["connected", "retained", "expired", "connected"]
    assert not server.active_ws and len(server.active_bot) == 2
    result.update(states=states, retained=sorted(server.active_bot), replaced=newer.frames,
                  failures=sorted(trace[-4:]), closed=[s.closed for s in (a, b, other, newer, final)])
    server.bot_connect_def.clear()

    @server.on_bot_connect
    async def bad_signature(required_argument):
        raise AssertionError("invalid connection callback executed")

    # Binding an async function's arguments can raise before a coroutine
    # exists. Native GsServer keeps the accepted connection in this case.
    bad = LocalAdapter()
    accepted = await attach(bad, "bad-signature")
    assert accepted is server.active_bot["bad-signature"] and bad.accepted
    await detach("bad-signature", bad)
    result["bad_signature"] = [bad.accepted, bad.closed]
    return result


async def local_task_encoding():
    from unittest.mock import patch
    from gsuid_core import bot
    from gsuid_core.models import Event, Message

    connection = bot._Bot("local-task")
    event = Event(bot_id="adapter", real_bot_id="adapter", bot_self_id="self", user_type="group",
                  user_id="actor", group_id="room", task_id="preview", task_event=asyncio.Event())
    wrapper = bot.Bot(connection, event, is_command=True)
    try:
        await wrapper.send(Message("custom", object()))
    except TypeError:
        assert not event.task_event.is_set() and not connection.send_dict
    else:
        raise AssertionError("non-serializable local reply completed")

    frames = []
    encode = bot.msgjson.encode

    def capture(send):
        data = encode(send)
        frames.append(json.loads(data)["content"][0]["data"])
        return data

    with (
        patch.object(bot, "msgjson", SimpleNamespace(encode=capture)),
        patch.object(bot, "enable_forward", "全部拆成单独消息"),
    ):
        await wrapper.send(Message("node", [Message("text", "first"), Message("text", "last")]))
    assert frames == ["first", "last"] and event.task_event.is_set()
    result = await connection.wait_task(event.task_id, event.task_event)
    assert result.content[0].data == "last" and not connection.send_dict
    assert connection.clear_send_queue() == 0
    return frames


async def adapter_tasks(module):
    from gsuid_core.models import TaskContext

    connection = module._Bot("adapter", LocalAdapter())
    seen = []

    async def record(text):
        seen.append(text)

    # Submit all three before the consumer starts, so priority is observable.
    for priority, name in ((4, "late"), (1, "early"), (3, "middle")):
        connection.queue.put_nowait(TaskContext(coro=record(name), name=name, priority=priority))
    await connection._enqueue_send(record("discarded"))
    assert connection.clear_send_queue() == 1
    consumer = asyncio.create_task(connection._process())
    try:
        await asyncio.wait_for(connection.queue.join(), 3)
        assert seen == ["early", "middle", "late"]
        connection.start_send_worker()
        worker = connection._send_task
        connection.start_send_worker()
        assert worker is connection._send_task
        for letter in "ABC":
            await connection._enqueue_send(record(letter))
        await asyncio.wait_for(connection._send_queue.join(), 3)
        assert seen[-3:] == ["A", "B", "C"]
        messages = []
        for kind, target in (("direct", "actor"), ("group", "room")):
            done = asyncio.Event()
            await connection.target_send(
                "payload", kind, target, "adapter", "self", "mid", True, "actor",
                "room" if kind == "group" else None, "task", done,
            )
            assert done.is_set()
            result = await connection.wait_task("task", done)
            assert not connection.send_dict and not connection.bot.frames
            messages.append([result.bot_id, result.bot_self_id, result.target_type, result.target_id,
                             result.msg_id, result.echo, [[m.type, m.data] for m in result.content]])
        return {"order": seen, "messages": messages, "local_encoding": await local_task_encoding()}
    finally:
        tasks = [consumer]
        if connection._send_task:
            tasks.append(connection._send_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def native():
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    from gsuid_core import server
    from gsuid_core.gss import gss

    result = await exercise(gss, server, gss.connect, gss.disconnect)
    result["queues"] = await adapter_tasks(server)
    return result


async def loader(worker, work):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    from plugin_runtime import PluginRuntime
    from sayu_compat import install

    data = work / "data"
    install("fixture", "", data, runtime_mode="package")
    runtime = PluginRuntime(data)
    runtime.install(work, "fixture")
    try:
        return await exercise_registry(runtime.adapters)
    finally:
        await runtime.stop()


async def exercise_registry(registry):
    from gsuid_core import server as fixture
    from plugin_bindings import binding_scope
    from port_errors import Unsupported

    server = registry.server

    async def attach(sock, key):
        return await registry.attach(key, sock)

    result = await exercise(server, fixture, attach, registry.detach)
    with binding_scope("actor", "adapter", True):
        result["queues"] = await adapter_tasks(fixture)
    raw = server.active_bot["adapter-a"]
    target = ("group", "room", "adapter", "receiver")
    for operation in (raw.target_send("forbidden", *target),
                      raw.ban("actor", "room", 10, *target), raw.unsend("msg", *target)):
        try:
            await operation
        except Unsupported:
            continue
        raise AssertionError("adapter registration granted a control or delivery operation")
    rejected = LocalAdapter()
    for action in (server.connect(rejected, "untrusted"), server.disconnect("adapter-a")):
        try:
            await action
        except Unsupported:
            continue
        raise AssertionError("untrusted registration accepted")
    assert not rejected.accepted
    server.bot_connect_def.clear()
    started = asyncio.Event()

    @server.on_bot_connect
    async def pending():
        started.set()
        await asyncio.Event().wait()

    live = LocalAdapter()
    connection = asyncio.create_task(attach(live, "adapter-a"))
    await asyncio.wait_for(started.wait(), 5)
    background = asyncio.create_task(asyncio.Event().wait())
    server.active_bot["adapter-a"]._add_bg_task(background)
    from gsuid_core.models import TaskContext

    queued = server.active_bot["adapter-a"]
    running = asyncio.Event()
    cancelled = asyncio.Event()

    async def worker():
        running.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    queued.queue.put_nowait(TaskContext(worker(), "cancellation"))
    await asyncio.wait_for(running.wait(), 3)
    await registry.retire()
    assert cancelled.is_set() and queued._consumer.done() and queued._send_task.done()
    late = worker()
    try:
        queued.queue.put_nowait(TaskContext(late, "stale"))
    except Unsupported:
        assert late.cr_frame is None and queued.queue.empty()
    else:
        raise AssertionError("retired queue accepted late work")
    assert background.cancelled()
    await asyncio.gather(connection, return_exceptions=True)
    assert connection.cancelled()
    assert live.closed == [1001] and not server.active_bot and not server.active_ws
    assert not server.bot_connect_def
    try:
        server.on_bot_connect(pending)
    except Unsupported:
        assert not server.bot_connect_def
    else:
        raise AssertionError("retired server retained a new registration")
    try:
        await attach(rejected, "new")
    except Unsupported:
        assert not rejected.accepted
    else:
        raise AssertionError("registration was allowed after retirement")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--worker-sha256")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--native-child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.native_child:
        result = asyncio.run(native())
    else:
        if not args.worker or sha256(args.worker.read_bytes()).hexdigest() != args.worker_sha256:
            parser.error("provide a frozen --worker and its --worker-sha256")
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            copy_reference(args.reference, work)
            output = work / "native.json"
            subprocess.run([sys.executable, "-IB", "-X", "utf8", __file__,
                            "--native-child", "--output", str(output)], cwd=work, timeout=120, check=True)
            expected = json.loads(output.read_bytes())
        with tempfile.TemporaryDirectory() as tmp:
            actual = asyncio.run(loader(args.worker.resolve(), Path(tmp)))
        assert expected == actual, (expected["queues"], actual["queues"])
        result = dict(reference=COMMIT, worker_sha256=args.worker_sha256, native=expected, loader=actual)
    args.output.write_text(json.dumps(result, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
