"""Exercise owner replies through the real Core command gate and an offline worker."""

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace


from build_local import ROOT, archive, worker_archive
from sayu_build.plugin_profiles import sample_manifest

from contracts.messaging.command_fixture import (
    command_arguments, native_reference, mounted, packaged_fixture, drain, process_messages,
)
from contracts.support.native_contract import offline as deny_network
from contracts.support.host_fixture import sha
from contracts.paired import isolated_env
from contracts.support.runtime_fixture import sample_plugins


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
            for answer in answers.get(messages[-1], ()):
                await deliver(answer)

    answers = {
        "choose": ("red",), "again": ("green", "blue"), "next color": ("violet",),
        "single": ("one",), "single=one": ("two",), "later": ("chosen",),
    }
    transport = _Bot("test-platform-1", Socket())
    async with process_messages(transport):
        async with asyncio.timeout(16):
            for command in ("dialogue", "expired", "survey", "overlap", "duplicate", "cancel", "traffic", "plugin-error", "replaced"):
                await deliver(command)
                await drain(transport)
        return messages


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
    return json.dumps(sample_manifest(), ensure_ascii=False, indent=2).encode("utf8")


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

        @asynccontextmanager
        async def command(operation, name):
            start = len(ctx.calls)
            task = asyncio.create_task(adapter.handle_event(event(f"/ygl {route} {operation} {name}")))
            try:
                yield task, start
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        def reply(prompt, answer):
            code = re.search(r"/ygl ![0-9a-f]{16}", prompt)
            assert code, prompt
            return f"{code[0]} {answer}"

        # Each step specifies its ordered frame count and the owner's response.
        late_turns = {"expired": (2, 2), "survey": (2,)}
        observed = {}
        for operation in (("direct",) if local else ("direct", "account")):
            output = observed[operation] = []
            for name, turns in (
                ("dialogue", [(3, "red"), (2, "green"), (1, "blue")]),
                ("expired", []),
                ("survey", [(3, "violet")]),
                ("overlap", [(3, "one"), (2, "two")]),
                ("duplicate", [(3, "chosen")]),
                ("cancel", []),
                ("traffic", []),
                ("plugin-error", []),
                ("replaced", []),
            ):
                async with command(operation, name) as (work, start):
                    for step, (count, answer) in enumerate(turns):
                        start, prompt, lines = await turn(start, work, count)
                        output.extend(lines)
                        text = reply(prompt, answer)
                        if name == "dialogue":
                            if step == 0:
                                assert prompt.index("before") < prompt.index("choose")
                            foreign = event(text, "bob")
                            assert await adapter.handle_event(foreign) and foreign.call_llm is True
                        response = event(text)
                        assert await adapter.handle_event(response) is None
                        if name == "dialogue":
                            assert response.call_llm is True
                            assert await adapter.handle_event(event(text))
                    assert await asyncio.wait_for(work, 10) is None
                    # Expired and survey prompts have already lost their reply grants.
                    for count in late_turns.get(name, ()):
                        start, prompt, lines = await turn(start, work, count)
                        output.extend(lines)
                        assert await adapter.handle_event(event(reply(prompt, "late")))
                    output.extend(transcript(await received(start, work)))
                    assert len(ctx.calls) == start + 1
                    assert not core.command_dialogues.pending, (operation, name)

        # Retiring a live command must invalidate its reply before a new
        # generation accepts input from the same sender.
        async with command("direct", "dialogue") as (waiting, sent):
            expected, pending, _ = await turn(sent, waiting, 3)
            stale = reply(pending, "stale")
            await enable(False)
            await asyncio.gather(waiting, return_exceptions=True)
            assert not core.command_dialogues.pending and not core.command_dialogues.turns
            assert len(ctx.calls) == expected
            await enable(True)
            assert await adapter.handle_event(event(stale))
            assert len(ctx.calls) == expected
            await enable(False)
        return observed


def run_case(parser):
    args = command_arguments(parser, native, dialogue=True)
    if args is None:
        return
    with TemporaryDirectory() as temp:
        results = asyncio.run(exercise(Path(temp), args.core.resolve(), args.python and args.python.resolve(),
                                       args.local and args.local.resolve()))
    entry = "DialogueFixture.py" if args.local else "DialogueFixture/__init__.py"
    _, original = native_reference(
        args.native, {entry: (ROOT / "tests/dialogue_fixture.py").read_bytes()}, environment=isolated_env,
    )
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
