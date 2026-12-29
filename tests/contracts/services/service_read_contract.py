"""Compare SDK service calls in one native process and across two YGL modules."""

import asyncio
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile


from build_local import ROOT, build

from contracts.messaging.command_fixture import (
    command_arguments, native_reference, mounted, verified_manifest,
)
from contracts.support.reference import COMMIT
from contracts.support.native_contract import offline
from contracts.support.host_fixture import sha
from contracts.paired import isolated_env
from contracts.messaging.sdk_triggers_contract import native_messages, native_plugins, text_inputs

PLUGINS = {"notebook": "Notebook", "reader": "Reader"}
TURNS = [
    ("reader", "find red"), ("notebook", "save red"), ("reader", "cancel"),
    ("reader", "cached"), ("reader", "cancel-hold"), ("reader", "find red"),
]


async def native():
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    names = [name + ".py" for name in PLUGINS.values()]
    async with native_plugins(names, databases=("Notebook",)):
        messages = text_inputs([("alice", text) for _, text in TURNS], group_last=False)
        frames = await native_messages(messages)
        return [f[0]["text"] for f in frames if len(f) == 1]


def source(route):
    return (ROOT / f"tests/{route}_fixture.py").read_bytes()


async def exercise(root, checkout, local):
    bundle = root / "pair.zip"

    def setup():
        workers = build(
            local=local, plugins=list(PLUGINS), offline=True, fresh_data=True, target=bundle,
            read_services=[f"reader=notebook:Notebook:{name}" for name in (
                "lookup", "describe", "slow", "write", "cached", "broken", "hold",
            )],
        )
        for route, binding in workers.items():
            assert not Path(binding[-1]).exists()
            with ZipFile(binding[3]) as plugin:
                assert plugin.read(PLUGINS[route] + ".py") == source(route)
        return verified_manifest(root, bundle, workers)

    async with mounted(root, checkout, "reader", setup, dependencies=("notebook",)) as fixture:
        from sayu_loader.sayu.service_reads import _pending

        async def call(route, command, actor="alice", operation="direct", *, silent=False):
            ctx = fixture.context
            before = len(ctx.calls)
            e = fixture.event("FriendMessage", context=ctx, message=f"/ygl {route} {operation} {command}")
            e.get_self_id = lambda: "fixture-bot"
            e.sender = e.conversation = actor
            e.should_call_llm = lambda suppressed: setattr(e, "call_llm", suppressed)
            returned = await fixture.adapter.handle_event(e)
            assert not _pending
            if silent:
                assert returned is None and len(ctx.calls) == before
                return
            if len(ctx.calls) == before:
                assert returned is not None
                return ("host", returned)
            assert len(ctx.calls) == before + 1
            session, chain = ctx.calls[before]
            assert session.endswith(":FriendMessage:" + actor)
            return "".join(piece.text for piece in chain.chain)

        values = [await call(route, text) for route, text in TURNS]
        assert values == ["- (0.0)", "saved", "cancelled 0", "red", "cancelled 0", "red (1.5)"], values
        assert await call("reader", "find red", actor="bob") == "- (0.0)"
        assert await call("reader", "cached", actor="bob") == "-"
        assert await call("reader", "cached") == "red"
        assert await call("reader", "blocked") == "not connected"
        assert await call("reader", "probe", operation="query") == "not connected"
        assert await call("reader", "probe") == "connected"
        refusal = await call("reader", "write")
        assert refusal == "Unsupported", refusal
        assert await call("reader", "broken") == "ServiceError"
        assert await call("reader", "find unexpected") == "- (0.0)"
        provider = "sayu_loader/notebook"
        # A call blocked inside the provider must not take the reader
        # worker down with it when Core cancels the dependency task.
        pending = asyncio.create_task(call("reader", "hold", silent=True))
        try:
            async with asyncio.timeout(10):
                while not any(item.claimed for item in _pending.values()):
                    if pending.done():
                        raise AssertionError("service returned before it was claimed")
                    await asyncio.sleep(0.01)
            ticket, = _pending.values()
            reader = ticket.caller
            process = reader.process
            assert process is not None
            await fixture.enable(False, provider)
            await asyncio.wait_for(pending, 10)
            assert reader.process is process and process.returncode is None
        finally:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        stopped = await call("reader", "probe")
        assert stopped == ("host", "模块或依赖服务暂时不可用。"), stopped
        await fixture.enable(True, provider)
        assert await call("reader", "interruptions") == "1"
        assert await call("reader", "find red") == values[-1]
        assert reader.process is process and process.returncode is None
        await fixture.enable(False)
        await fixture.enable(True)
        assert await call("reader", "find red") == values[-1]
        return dict(loader=values, bundle=sha(bundle.read_bytes()))


def run_case(parser):
    args = command_arguments(parser, native, output=True)
    if args is None:
        return
    entries = {name + ".py": source(route) for route, name in PLUGINS.items()}
    proof, frames = native_reference(args.native, entries, environment=isolated_env)
    report = dict(proof, native=frames, reference=COMMIT)
    with TemporaryDirectory() as temp:
        report.update(asyncio.run(exercise(Path(temp), args.core.resolve(), args.local.resolve())))
    assert report["native"] == report["loader"]
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
