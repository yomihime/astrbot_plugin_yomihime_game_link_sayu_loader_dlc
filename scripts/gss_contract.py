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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from current_reference import COMMIT, REFERENCE, copy_reference  # noqa: E402
from native_contract import offline  # noqa: E402


class LocalAdapter:
    def __init__(self):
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
    return result


async def native():
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    from gsuid_core import server
    from gsuid_core.gss import gss

    return await exercise(gss, server, gss.connect, gss.disconnect)


async def loader(worker):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    from plugin_gss import install_gss
    from port_errors import Unsupported

    fixture = SimpleNamespace()
    registry = install_gss(lambda name: SimpleNamespace(), fixture)
    server = registry.server

    async def attach(sock, key):
        return await registry.attach(key, sock)

    result = await exercise(server, fixture, attach, registry.detach)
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
    await registry.retire()
    assert background.cancelled()
    await asyncio.gather(connection, return_exceptions=True)
    assert connection.cancelled()
    assert live.closed == [1001] and not server.active_bot and not server.active_ws
    assert not server.bot_connect_def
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
        actual = asyncio.run(loader(args.worker.resolve()))
        assert expected == actual
        result = dict(reference=COMMIT, worker_sha256=args.worker_sha256, native=expected, loader=actual)
    args.output.write_text(json.dumps(result, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
