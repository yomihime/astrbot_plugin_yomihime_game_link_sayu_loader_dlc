"""Exercise owner replies through the real Core command gate and an offline worker."""

import argparse
import asyncio
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from build_local import MANIFEST, ROOT, archive, worker_archive  # noqa: E402
from contracts.messaging.command_fixture import mounted, packaged_fixture  # noqa: E402
from contracts.support.reference import REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import offline as deny_network  # noqa: E402
from contracts.integration.paired_dispatch_contract import loopback, sha  # noqa: E402
from contracts.support.paired_worker import isolated_env  # noqa: E402
from contracts.support.runtime_fixture import sample_plugins  # noqa: E402


async def native():
    sys.addaudithook(deny_network)
    sys.path.insert(0, str(Path.cwd()))
    from gsuid_core.bot import _Bot
    from gsuid_core.handler import handle_event
    from gsuid_core.models import Message, MessageReceive
    from gsuid_core.server import GsServer
    from starlette.websockets import WebSocketState

    server = GsServer()
    plugin, = (Path.cwd() / "gsuid_core/plugins").glob("DialogueFixture*")
    entry, = server.load_plugin(plugin)
    assert server.cached_import(*entry) is not None
    messages = []

    async def deliver(text):
        await handle_event(transport, MessageReceive(
            bot_id="test-platform-1", bot_self_id="fixture-bot", user_id="alice",
            user_type="direct", user_pm=6, msg_id="message-" + text,
            content=[Message("text", text)],
        ))

    class Socket:
        application_state = WebSocketState.CONNECTED

        async def send_bytes(self, data):
            packet = json.loads(data)
            assert packet["target_type"] == "direct" and packet["target_id"] == "alice"
            messages.extend(p["data"] for p in packet["content"])
            if messages[-1] == "choose":
                await deliver("red")
            elif messages[-1] == "again":
                await deliver("green")
                await deliver("blue")
            elif messages[-1] == "next color":
                await deliver("violet")
            elif messages[-1] == "single":
                await deliver("one")
            elif messages[-1] == "single=one":
                await deliver("two")
            elif messages[-1] == "later":
                await deliver("chosen")

    transport = _Bot("test-platform-1", Socket())
    transport.start_send_worker()
    process = asyncio.create_task(transport._process())
    try:
        async with asyncio.timeout(16):
            for command in ("dialogue", "expired", "survey", "overlap", "duplicate", "cancel", "traffic", "plugin-error", "replaced"):
                await deliver(command)
                await transport.queue.join()
                await transport._send_queue.join()
        return messages
    finally:
        process.cancel()
        transport._send_task.cancel()
        await asyncio.gather(process, transport._send_task, return_exceptions=True)


def reference(python, *, single=False):
    with TemporaryDirectory() as temp:
        root = Path(temp)
        copy_reference(REFERENCE, root)
        target = root / "gsuid_core/plugins" / (
            "DialogueFixture.py" if single else "DialogueFixture/__init__.py"
        )
        target.parent.mkdir(parents=True)
        target.write_bytes((ROOT / "tests/dialogue_fixture.py").read_bytes())
        subprocess.run(
            [python, "-IB", "-X", "utf8", Path(__file__).resolve(), "--native-child"],
            cwd=root, env=isolated_env(root), check=True, timeout=90,
        )
        return json.loads((root / "results.json").read_bytes())


def check_failed_entry(root, binding):
    """A worker with no loaded entry point must fail before announcing readiness."""
    source = root / "broken"
    source.mkdir()
    (source / "DialogueFixture.py").write_text(
        'raise ImportError("private dependency details")\n', encoding="utf8"
    )
    result = subprocess.run(
        [binding[0], "-IB", binding[1], source, root / "broken-data"],
        cwd=root, input=b"", stdout=subprocess.PIPE, check=True, timeout=60,
    )
    assert int.from_bytes(result.stdout[:4], "big") == len(result.stdout) - 4
    assert json.loads(result.stdout[4:]) == {
        "error": "missing_port", "phase": "startup", "type": "ImportError",
    }


def account_fixture(root, python):
    sys.path.insert(0, str(ROOT / "packages"))
    lock = {"package": "DialogueFixture", "prefix": "dlg", "module_id": "sayusr"}
    worker = worker_archive(lock, offline=True)
    source = archive({"DialogueFixture/__init__.py": (ROOT / "tests/dialogue_fixture.py").read_bytes()})
    (root / "worker.pyz").write_bytes(worker)
    (root / "fixture.zip").write_bytes(source)
    binding = (
        str(python), str(root / "worker.pyz"), sha(worker),
        str(root / "fixture.zip"), sha(source), str(root / "worker-data"),
    )
    sys.modules["sayu_loader.sayu.runtime"] = SimpleNamespace(
        WORKERS={"starrail": binding}, PLUGINS=sample_plugins()
    )
    return (ROOT / MANIFEST).read_bytes()


async def exercise(root, checkout, python, local):
    route, key_name = ("dialogue", "dialogue") if local else ("sayusr", "starrail")

    def setup():
        if not local:
            return account_fixture(root, python)
        return packaged_fixture(
            root, local, route, ROOT / "tests/dialogue_fixture.py", "DialogueFixture.py",
            check=check_failed_entry,
        )

    async with mounted(root, checkout, route, setup) as fixture:
        _Event = fixture.event
        ctx, adapter, core = fixture.context, fixture.adapter, fixture.core
        owner, enable = fixture.owner, fixture.enable

        def event(text, actor="alice"):
            e = _Event("FriendMessage", context=ctx, message=text)
            e.get_self_id = lambda: "fixture-bot"
            e.sender = e.conversation = actor
            e.should_call_llm = lambda suppressed: setattr(e, "call_llm", suppressed)
            return e

        async def received(index, work):
            async with asyncio.timeout(12):
                while len(ctx.calls) <= index and not work.done():
                    await asyncio.sleep(0.01)
            if len(ctx.calls) <= index:
                raise AssertionError(("missing message", index, await work))
            session, chain = ctx.calls[index]
            assert session.endswith(":FriendMessage:alice")
            return "\n".join(piece.text for piece in chain.chain)

        def transcript(message):
            if hasattr(sys.modules["yomihime_game_link_sdk"], "CommandReply"):
                return [] if re.fullmatch(r"请在当前私聊发送 /ygl ![0-9a-f]{16} 你的回答", message) else [message]
            title, subject, *lines = message.splitlines()
            if title == "等待回复":
                assert subject == owner
                assert re.fullmatch(r"请在当前私聊发送 /ygl ![0-9a-f]{16} 你的回答", lines.pop())
            else:
                assert (title, subject) == ("Sayu Loader", key_name)
            return lines

        async def turn(index, work, count):
            if not hasattr(sys.modules["yomihime_game_link_sdk"], "CommandReply"):
                count = 1
            messages = [await received(index + step, work) for step in range(count)]
            return index + count, "\n".join(messages), [
                line for message in messages for line in transcript(message)
            ]

        observed = {}
        for operation in (("direct",) if local else ("direct", "account")):
            first = len(ctx.calls)
            work = asyncio.create_task(adapter.handle_event(event(f"/ygl {route} {operation} dialogue")))
            try:
                output = observed[operation] = []
                next_message = first
                for step, answer in enumerate(("red", "green", "blue")):
                    next_message, prompt, lines = await turn(next_message, work, 3 - step)
                    code = re.search(r"/ygl ![0-9a-f]{16}", prompt)
                    assert code, prompt
                    if step == 0:
                        assert prompt.index("before") < prompt.index("choose")
                    output.extend(lines)
                    text = f"{code[0]} {answer}"
                    foreign = event(text, "bob")
                    assert await adapter.handle_event(foreign) and foreign.call_llm is True
                    response = event(text)
                    assert await adapter.handle_event(response) is None and response.call_llm is True
                    assert await adapter.handle_event(event(text))
                assert await work is None
                final = await received(next_message, work)
                output.extend(transcript(final))
                assert len(ctx.calls) == next_message + 1
                assert not core.command_dialogues.pending
            finally:
                if not work.done():
                    work.cancel()
                    await asyncio.gather(work, return_exceptions=True)
            start = len(ctx.calls)
            wait = asyncio.create_task(adapter.handle_event(event(f"/ygl {route} {operation} expired")))
            assert await asyncio.wait_for(wait, 10) is None
            for index in range(3):
                start, message, lines = await turn(start, wait, 2 if index < 2 else 1)
                output.extend(lines)
                if index < 2:
                    code = re.search(r"/ygl ![0-9a-f]{16}", message)
                    assert code and await adapter.handle_event(event(f"{code[0]} late"))
            assert len(ctx.calls) == start
            assert not core.command_dialogues.pending
            work = asyncio.create_task(adapter.handle_event(event(f"/ygl {route} {operation} survey")))
            try:
                start, message, lines = await turn(start, work, 3)
                output.extend(lines)
                code = re.search(r"/ygl ![0-9a-f]{16}", message)
                assert code and await adapter.handle_event(event(f"{code[0]} violet")) is None
                assert await asyncio.wait_for(work, 10) is None
                start, message, lines = await turn(start, work, 2)
                output.extend(lines)
                late = re.search(r"/ygl ![0-9a-f]{16}", message)
                assert late and await adapter.handle_event(event(f"{late[0]} late"))
                output.extend(transcript(await received(start, work)))
                assert len(ctx.calls) == start + 1
                assert not core.command_dialogues.pending
            finally:
                if not work.done():
                    work.cancel()
                    await asyncio.gather(work, return_exceptions=True)
            for name, turns in (
                ("overlap", [(3, "one"), (2, "two")]),
                ("duplicate", [(3, "chosen")]),
                ("cancel", []),
                ("traffic", []),
                ("plugin-error", []),
                ("replaced", []),
            ):
                start = len(ctx.calls)
                work = asyncio.create_task(adapter.handle_event(event(f"/ygl {route} {operation} {name}")))
                try:
                    for count, answer in turns:
                        start, message, lines = await turn(start, work, count)
                        output.extend(lines)
                        code = re.search(r"/ygl ![0-9a-f]{16}", message)
                        assert code and await adapter.handle_event(event(f"{code[0]} {answer}")) is None
                    assert await asyncio.wait_for(work, 10) is None
                    output.extend(transcript(await received(start, work)))
                    assert len(ctx.calls) == start + 1
                    assert not core.command_dialogues.pending
                finally:
                    if not work.done():
                        work.cancel()
                        await asyncio.gather(work, return_exceptions=True)
        # Retiring a live command must invalidate its reply before a new
        # generation accepts input from the same sender.
        sent = len(ctx.calls)
        waiting = asyncio.create_task(adapter.handle_event(event(f"/ygl {route} direct dialogue")))
        try:
            expected, pending, _ = await turn(sent, waiting, 3)
            code = re.search(r"/ygl ![0-9a-f]{16}", pending)
            assert code
            await enable(False)
            await asyncio.gather(waiting, return_exceptions=True)
            assert not core.command_dialogues.pending and not core.command_dialogues.turns
            assert len(ctx.calls) == expected
            await enable(True)
            assert await adapter.handle_event(event(f"{code[0]} stale"))
            assert len(ctx.calls) == expected
            await enable(False)
        finally:
            if not waiting.done():
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)
        return observed


if __name__ == "__main__":
    if sys.argv[1:] == ["--native-child"]:
        Path("results.json").write_text(json.dumps(asyncio.run(native())), encoding="utf8")
        raise SystemExit
    parser = argparse.ArgumentParser()
    parser.add_argument("--core", required=True, type=Path)
    fixture = parser.add_mutually_exclusive_group(required=True)
    fixture.add_argument("--python", type=Path)
    fixture.add_argument("--local", type=Path, help="private root with the prepared dialogue fixture")
    parser.add_argument("--native", required=True, type=Path)
    args = parser.parse_args()
    sys.addaudithook(loopback)
    with TemporaryDirectory() as temp:
        results = asyncio.run(exercise(Path(temp), args.core.resolve(), args.python and args.python.resolve(),
                                       args.local and args.local.resolve()))
    original = reference(args.native.resolve(), single=bool(args.local))
    assert original == [
        "before", "choose", "again", "result=red/green/blue",
        "single wait", "multiple wait", "result=expired",
        "options", "next color", "last color", "survey=violet",
        "multiple", "single", "single=one", "multi=two",
        "earlier", "later", "latest=chosen", "still active", "active=1 completed=9",
        "peer delivered", "copied trigger",
    ], original
    expected = {"direct": original}
    if not args.local:
        expected["account"] = original
    assert results == expected, results
