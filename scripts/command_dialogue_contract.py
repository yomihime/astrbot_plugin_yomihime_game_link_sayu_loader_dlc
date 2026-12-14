"""Exercise owner replies through the real Core command gate and an offline worker."""

import argparse
import asyncio
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_local import ROOT, archive, worker_archive  # noqa: E402
from current_reference import REFERENCE, copy_reference  # noqa: E402
from native_contract import offline as deny_network  # noqa: E402
from paired_dispatch_contract import loopback, sha  # noqa: E402


async def native():
    sys.addaudithook(deny_network)
    sys.path.insert(0, str(Path.cwd()))
    from gsuid_core.bot import _Bot
    from gsuid_core.handler import handle_event
    from gsuid_core.models import Message, MessageReceive
    from gsuid_core.server import GsServer
    from starlette.websockets import WebSocketState

    server = GsServer()
    entry, = server.load_plugin(Path.cwd() / "gsuid_core/plugins/DialogueFixture")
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

    transport = _Bot("test-platform-1", Socket())
    transport.start_send_worker()
    process = asyncio.create_task(transport._process())
    try:
        async with asyncio.timeout(16):
            await deliver("dialogue")
            await transport.queue.join()
            await transport._send_queue.join()
            await deliver("expired")
            await transport.queue.join()
            await transport._send_queue.join()
        return messages
    finally:
        process.cancel()
        transport._send_task.cancel()
        await asyncio.gather(process, transport._send_task, return_exceptions=True)


def reference(python):
    with TemporaryDirectory() as temp:
        root = Path(temp)
        copy_reference(REFERENCE, root)
        target = root / "gsuid_core/plugins/DialogueFixture/__init__.py"
        target.parent.mkdir(parents=True)
        target.write_bytes((ROOT / "tests/dialogue_fixture.py").read_bytes())
        subprocess.run(
            [python, "-IB", "-X", "utf8", Path(__file__).resolve(), "--native-child"],
            cwd=root, check=True, timeout=90,
        )
        return json.loads((root / "results.json").read_bytes())


async def exercise(root, checkout, python):
    sys.path[:0] = [str(checkout), str(ROOT / "packages")]
    import tests
    import yomihime_game_link_sdk as sdk
    from tests.host.test_astrbot_runtime import _Context, _Event, _MessageChain, _Plain
    from ygl_test_subject.adapters.astrbot.command_bridge import AstrBotCommandBridge
    from ygl_test_subject.adapters.astrbot.message_port import AstrBotMessagePort
    from ygl_test_subject.adapters.astrbot.runtime import AstrBotRuntime
    from ygl_test_subject.core.contracts.administration import AdminOperation
    from ygl_test_subject.extensions.discovery import discover_packages
    from ygl_test_subject.extensions.hot_update_protocol import b05_manifest_bytes, parse_package_manifest
    from ygl_test_subject.infrastructure.secret_codec import AESGCMSecretCodec
    from ygl_test_subject.presentation.rendering import GenericDisplayRenderer, RenderingBounds
    from ygl_test_subject.services.core_runtime import CoreRuntime

    assert Path(tests.__file__).resolve().parent.parent == checkout
    assert Path(sdk.__file__).resolve().is_relative_to(checkout)
    lock = {"package": "DialogueFixture", "prefix": "dlg", "module_id": "sayusr"}
    worker = worker_archive(lock, offline=True)
    source = archive({"DialogueFixture/__init__.py": (ROOT / "tests/dialogue_fixture.py").read_bytes()})
    (root / "worker.pyz").write_bytes(worker)
    (root / "fixture.zip").write_bytes(source)
    binding = (
        str(python), str(root / "worker.pyz"), sha(worker),
        str(root / "fixture.zip"), sha(source), str(root / "worker-data"),
    )
    sys.modules["sayu_loader._api_v2"] = sdk
    sys.modules["sayu_loader.sayu.runtime"] = SimpleNamespace(WORKERS={"starrail": binding})
    from sayu_loader.sayu import module

    assert module.WORKERS["starrail"] == binding
    raw = (ROOT / "packages/sayu_loader/yomihime.manifest.json").read_bytes()
    manifest = json.loads(b05_manifest_bytes(parse_package_manifest(raw, host_install=True)))
    spec, = [m for m in manifest["modules"] if m["module_id"] == "sayusr"]
    manifest["modules"] = [spec]
    manifest["module_order"] = [spec["module_id"]]
    spec["factory_entry"] = "factory:Factory"
    package = root / "extensions/sayu_loader"
    package.mkdir(parents=True)
    (package / "factory.py").write_text(
        "from sayu_loader.sayu.module import StarRailFactory as Factory\n", encoding="utf8"
    )
    (package / "yomihime.manifest.json").write_text(json.dumps(manifest), encoding="utf8")
    declaration, = discover_packages(package.parent)
    assert declaration.valid, declaration.diagnostic
    ctx = _Context()
    adapter = AstrBotRuntime(ctx, plugin_root=checkout, data_dir=root / "adapter")
    ingress = adapter._message_ingress
    port = AstrBotMessagePort(
        ctx, plain_factory=_Plain, chain_factory=lambda parts: _MessageChain(list(parts)),
        command_current=lambda item: core.accepting and ingress.validate(sdk.InvocationOrigin.COMMAND, item),
    )
    key = secrets.token_bytes(32)
    owner = "sayu_loader/sayusr"

    async def offline(request):
        raise AssertionError("dialogue fixture must not make remote requests")

    sources = {s["source_id"] for s in spec["sources"]}

    async def health(module_id, source):
        # External service availability is a fixture input. No game request is permitted.
        available = module_id == owner and source in sources
        return sdk.CapabilityHealth(sdk.HealthStatus.AVAILABLE if available else sdk.HealthStatus.UNAVAILABLE)

    core = CoreRuntime(
        database=root / "core.sqlite", extension_root=root / "extensions",
        file_root=root / "files", secret_root=root / "secrets",
        secret_codec=AESGCMSecretCodec(SimpleNamespace(get_key=lambda: key)),
        renderer=GenericDisplayRenderer(RenderingBounds(4000, 150, 64, 100, 1, 1, 1, 64, 16)),
        message_port=port, http_transport=offline, source_health=health,
        display_limits=sdk.DisplayLimits(4, 16384),
        admin_context_validator=lambda *_: False,
        host_ingress_validator=ingress.validate,
        host_message_current_validator=ingress.current,
        config_principal_id="fixture-config", identity_namespace="fixture",
        pump_interval=3600, command_timeout=25, cleanup_timeout=8,
        managed_module_owners={owner},
    )
    start = await core.start()
    try:
        assert not start.extension_failures, start.extension_failures
        admin = core.admin_authorization.register_source(
            "dialogue-fixture", resources=core.admin_operations.module_resources(),
            operations={AdminOperation.SET_ENABLED},
        )

        async def enable(on):
            request = object()
            proof = admin.issue(
                subject="fixture", request=request, expiry=time.time() + 60,
                operations=admin.operations, resources=admin.resources,
                live=lambda actual: actual is request,
            )
            try:
                status = await core.admin_operations.set_enabled(
                    None, owner, on, expected_registry_revision=core.registry.snapshot().revision,
                    authorization=proof,
                )
                assert status.lifecycle.value == ("active" if on else "stopped"), status.lifecycle
            finally:
                admin.end(proof)

        await enable(True)
        adapter._core = core
        adapter._bridge = AstrBotCommandBridge(core.registry)
        adapter._ready = core.accepting

        def event(text, actor="alice"):
            e = _Event("FriendMessage", context=ctx, message=text)
            e.get_self_id = lambda: "fixture-bot"
            e.sender = e.conversation = actor
            e.should_call_llm = lambda enabled: setattr(e, "llm", enabled)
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
            title, subject, *lines = message.splitlines()
            if title == "等待回复":
                assert subject == owner
                assert re.fullmatch(r"请在当前私聊发送 /ygl ![0-9a-f]{16} 你的回答", lines.pop())
            else:
                assert (title, subject) == ("Sayu Loader", "starrail")
            return lines

        observed = {}
        for operation in ("direct", "account"):
            first = len(ctx.calls)
            work = asyncio.create_task(adapter.handle_event(event(f"/ygl sayusr {operation} dialogue")))
            try:
                output = observed[operation] = []
                for step, answer in enumerate(("red", "green", "blue")):
                    prompt = await received(first + step, work)
                    code = re.search(r"/ygl ![0-9a-f]{16}", prompt)
                    assert code, prompt
                    if step == 0:
                        assert prompt.index("before") < prompt.index("choose")
                    output.extend(transcript(prompt))
                    text = f"{code[0]} {answer}"
                    foreign = event(text, "bob")
                    assert await adapter.handle_event(foreign) and foreign.llm is False
                    response = event(text)
                    assert await adapter.handle_event(response) is None and response.llm is False
                    assert await adapter.handle_event(event(text))
                assert await work is None
                final = await received(first + 3, work)
                output.extend(transcript(final))
                assert len(ctx.calls) == first + 4
                assert not core.command_dialogues.pending
            finally:
                if not work.done():
                    work.cancel()
                    await asyncio.gather(work, return_exceptions=True)
            start = len(ctx.calls)
            wait = asyncio.create_task(adapter.handle_event(event(f"/ygl sayusr {operation} expired")))
            assert await asyncio.wait_for(wait, 10) is None
            assert len(ctx.calls) == start + 3
            for index in range(3):
                message = await received(start + index, wait)
                output.extend(transcript(message))
                if index < 2:
                    code = re.search(r"/ygl ![0-9a-f]{16}", message)
                    assert code and await adapter.handle_event(event(f"{code[0]} late"))
            assert not core.command_dialogues.pending
        # Retiring a live command must invalidate its reply before a new
        # generation accepts input from the same sender.
        sent = len(ctx.calls)
        waiting = asyncio.create_task(adapter.handle_event(event("/ygl sayusr direct dialogue")))
        try:
            pending = await received(sent, waiting)
            code = re.search(r"/ygl ![0-9a-f]{16}", pending)
            assert code
            await enable(False)
            await asyncio.gather(waiting, return_exceptions=True)
            assert not core.command_dialogues.pending and not core.command_dialogues.turns
            assert len(ctx.calls) == sent + 1
            await enable(True)
            assert await adapter.handle_event(event(f"{code[0]} stale"))
            assert len(ctx.calls) == sent + 1
            await enable(False)
        finally:
            if not waiting.done():
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)
        return observed
    finally:
        assert await core.close(timeout=10)


if __name__ == "__main__":
    if sys.argv[1:] == ["--native-child"]:
        Path("results.json").write_text(json.dumps(asyncio.run(native())), encoding="utf8")
        raise SystemExit
    parser = argparse.ArgumentParser()
    parser.add_argument("--core", required=True, type=Path)
    parser.add_argument("--python", required=True, type=Path)
    parser.add_argument("--native", required=True, type=Path)
    args = parser.parse_args()
    sys.addaudithook(loopback)
    with TemporaryDirectory() as temp:
        results = asyncio.run(exercise(Path(temp), args.core.resolve(), args.python.resolve()))
    original = reference(args.native.resolve())
    assert original == [
        "before", "choose", "again", "result=red/green/blue",
        "single wait", "multiple wait", "result=expired",
    ], original
    assert results == {"direct": original, "account": original}, results
