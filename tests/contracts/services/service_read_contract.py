"""Compare SDK service calls in one native process and across two YGL modules."""

import argparse
import asyncio
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from build_local import ROOT, build  # noqa: E402
from contracts.messaging.command_fixture import mounted, verified_manifest  # noqa: E402
from contracts.support.reference import COMMIT, REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.integration.paired_dispatch_contract import loopback, sha  # noqa: E402
from contracts.support.paired_worker import isolated_env  # noqa: E402
from contracts.plugins.sdk_plugin_contract import native_messages  # noqa: E402

PLUGINS = {"notebook": "Notebook", "reader": "Reader"}
TURNS = [
    ("reader", "find red"), ("notebook", "save red"), ("reader", "cancel"),
    ("reader", "cached"), ("reader", "cancel-hold"), ("reader", "find red"),
]


async def native():
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    from gsuid_core import server, shutdown
    from gsuid_core.gss import gss
    from gsuid_core.utils.database import base_models

    await base_models.init_database()
    from gsuid_core.utils.database.startup import ensure_core_database_tables

    await ensure_core_database_tables()
    for name in PLUGINS.values():
        entry, = gss.load_plugin(name + ".py")
        assert gss.cached_import(*entry) is not None
    try:
        await server.core_start_before_execute()
        await server.core_start_execute()
        frames = await native_messages([("alice", text) for _, text in TURNS], group_last=False)
        return [f[0]["text"] for f in frames if len(f) == 1]
    finally:
        shutdown.shutdown_event.set()
        await server.core_shutdown_execute()
        await sys.modules["plugins.Notebook"].db.dispose()
        await base_models.engine.dispose()


def source(route):
    return (ROOT / f"tests/{route}_fixture.py").read_bytes()


def reference(exe):
    with TemporaryDirectory() as temp:
        root = Path(temp)
        proof = copy_reference(REFERENCE, root)
        for route, name in PLUGINS.items():
            target = root / "gsuid_core/plugins" / (name + ".py")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source(route))
        subprocess.run([exe, "-IB", "-X", "utf8", Path(__file__).resolve(), "--native-child"],
                       cwd=root, env=isolated_env(root), check=True, timeout=90)
        return dict(proof, native=json.loads((root / "answers.json").read_bytes()))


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


def main():
    if sys.argv[1:] == ["--native-child"]:
        Path("answers.json").write_text(json.dumps(asyncio.run(native())), encoding="utf8")
        return
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("core", "local", "native", "output"):
        parser.add_argument("--" + arg, type=Path, required=True)
    args = parser.parse_args()
    sys.addaudithook(loopback)
    report = dict(reference(args.native.resolve()), reference=COMMIT)
    with TemporaryDirectory() as temp:
        report.update(asyncio.run(exercise(Path(temp), args.core.resolve(), args.local.resolve())))
    assert report["native"] == report["loader"]
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
