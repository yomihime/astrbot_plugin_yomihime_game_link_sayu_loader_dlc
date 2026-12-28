"""Run a frozen DLC chat through Core's trusted AstrBot ingress and a real worker.

Uses Core's synthetic AstrBot event and a private extension directory. The
receiver comes solely from the event's adapter accessor. No host or account
service is contacted. The worker observer records only synthetic bot identities.
"""

import argparse
import asyncio
from contextlib import AsyncExitStack
from hashlib import sha256
import json
from pathlib import Path
import secrets
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

COMMAND = "sr停云别名列表"
EXPECTED = "[星铁] 角色【停云】别名列表：\n停云、屑狐狸、骚狐狸"


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def worker_probe(archive, source, data):
    from contracts.delivery.player_delivery_contract import offline_worker

    seen = set()
    evidence = Path(data) / "fixture-receiver.jsonl"
    def observe(frame, kind, arg):
        if (kind != "call" or frame.f_code.co_name != "sr_alias_list" or
                not frame.f_globals.get("__name__", "").endswith(".starrailuid_alias")):
            return
        bot, ev = frame.f_locals["bot"], frame.f_locals["ev"]
        if ev.msg_id in seen:
            return
        seen.add(ev.msg_id)
        row = dict(callback=frame.f_code.co_name, source=digest(Path(frame.f_code.co_filename)),
                   event_receiver=ev.bot_self_id, bot_receiver=bot.bot_self_id,
                   adapter=ev.bot_id, socket=ev.WS_BOT_ID, event_id=ev.msg_id)
        with evidence.open("a", encoding="utf8") as stream:
            stream.write(json.dumps(row) + "\n")
    sys.setprofile(observe)
    try:
        offline_worker(archive, source, data)
    finally:
        sys.setprofile(None)


async def verify(args, work):
    sys.path.insert(0, str(args.core))
    import tests
    import yomihime_game_link_sdk as sdk
    from tests.host.test_astrbot_runtime import _Event, _IdleTransport
    from tests.services.test_admin_operations import _MessagePort, _Renderer
    from ygl_test_subject.adapters.astrbot.runtime import _AstrBotMessageIngress, _MessageReceipts
    from ygl_test_subject.core.contracts.administration import AdminOperation
    from ygl_test_subject.extensions.hot_update_protocol import (
        b05_manifest_bytes, parse_package_manifest, parse_release,
    )
    from ygl_test_subject.extensions.disk_manifest import parse_manifest
    from ygl_test_subject.infrastructure.secret_codec import AESGCMSecretCodec
    from ygl_test_subject.services.core_runtime import CoreRuntime
    from ygl_test_subject.services.module_services import InvocationServiceBinder

    assert Path(tests.__file__).resolve().is_relative_to(args.core)
    assert Path(sdk.__file__).resolve().is_relative_to(args.core)
    assert digest(args.package) == args.sha256
    with ZipFile(args.package) as z:
        members = parse_release(z.read("release.json"))["files"]
        assert all(sha256(z.read(m["path"])).hexdigest() == m["sha256"] for m in members)
        manifest = json.loads(b05_manifest_bytes(parse_package_manifest(
            z.read("packages/sayu_loader/yomihime.manifest.json"), host_install=True
        )))
        z.extractall(work / "package")
    sys.path.insert(0, str(work / "package/packages"))
    sys.modules["sayu_loader._api_v2"] = sdk
    from sayu_loader.sayu import module as loader

    binding = loader.WORKERS["starrail"]
    assert digest(Path(binding[1])) == binding[2] and digest(Path(binding[3])) == binding[4]
    profile = work / "profile"
    loader.WORKERS["starrail"] = (*binding[:-1], str(profile))
    with ZipFile(binding[3]) as upstream:
        source, = [p for p in upstream.namelist() if p.endswith("/starrailuid_alias/__init__.py")]
        source_digest = sha256(upstream.read(source)).hexdigest()

    owner = "sayu_loader/sayusr"
    extension = work / "extensions/sayu_loader"
    extension.mkdir(parents=True)
    spec, = (row for row in manifest["modules"] if row["route"] == "sayusr")
    manifest["modules"], manifest["module_order"] = [spec], [spec["module_id"]]
    spec["factory_entry"] = "receiver_module:Factory"
    disk_manifest = json.dumps(manifest).encode()
    parse_manifest(disk_manifest)
    (extension / "yomihime.manifest.json").write_bytes(disk_manifest)
    (extension / "receiver_module.py").write_text(
        "from sayu_loader.sayu.module import StarRailFactory as Factory\n", encoding="utf8"
    )
    original_spawn = asyncio.create_subprocess_exec
    async def spawn(exe, flag1, flag2, archive, source, data, **kwargs):
        assert (flag1, flag2) == ("-I", "-B") and digest(Path(archive)) == binding[2]
        assert Path(data).resolve() == profile
        return await original_spawn(exe, "-IB", "-X", "utf8", __file__, "--worker-probe",
                                    str(archive), str(source), str(data), **kwargs)

    ingress = _AstrBotMessageIngress(object(), _MessageReceipts(), lambda *_: False)
    transport = _IdleTransport()
    key = secrets.token_bytes(32)
    core = CoreRuntime(database=work / "core.sqlite", extension_root=work / "extensions",
                       file_root=work / "files", secret_root=work / "secret",
                       secret_codec=AESGCMSecretCodec(SimpleNamespace(get_key=lambda: key)),
                       http_transport=transport, renderer=_Renderer(), message_port=_MessagePort(),
                       display_limits=sdk.DisplayLimits(2, 4096), admin_context_validator=lambda *_: False,
                       host_ingress_validator=ingress.validate, host_message_current_validator=ingress.current,
                       config_principal_id="synthetic", identity_namespace="synthetic",
                       managed_module_owners={owner}, pump_interval=3600, cleanup_timeout=10)
    rows = []
    exchange = loader.Module.exchange
    async def capture(module, request, **kwargs):
        context = kwargs["owner_context"]
        assert context.origin == "command" and context.parent_id is None
        rows[-1].update(sdk=context.bot_self_id, owner=context.module_id, projected=request["event"].get("bot_self_id"),
                        receiver_in_frame="bot_self_id" in request["event"], event_id=request["event"]["message_id"])
        original_bind = InvocationServiceBinder.bind
        wire = module.process.stdin
        original_write = wire.write
        async def bind(subject, view):
            scope = await original_bind(subject, view)
            assert scope.invocation is view is context
            rows[-1]["bound_scope"] = view.bot_self_id
            return scope
        def write(payload):
            actual = json.loads(payload)
            assert actual["text"] == COMMAND and actual["owner_action"] is True
            assert actual["event"] == request["event"]
            rows[-1]["wire_receiver"] = actual["event"].get("bot_self_id")
            return original_write(payload)
        with patch.object(InvocationServiceBinder, "bind", bind), patch.object(wire, "write", write):
            return await exchange(module, request, **kwargs)

    async with AsyncExitStack() as stack:
        stack.enter_context(patch.object(asyncio, "create_subprocess_exec", spawn))
        stack.enter_context(patch.object(tempfile, "tempdir", str(work)))
        stack.enter_context(patch.object(loader.Module, "exchange", capture))
        await core.start()
        stack.push_async_callback(core.close, timeout=15)
        admin = core.admin_authorization.register_source("fixture", resources=core.admin_operations.module_resources(),
                                                         operations={AdminOperation.SET_ENABLED})
        target = object()
        grant = admin.issue(subject="fixture", request=target, expiry=time.time()+60,
                            operations=admin.operations, resources=admin.resources, live=lambda x: x is target)
        try:
            await core.admin_operations.set_enabled(None, owner, True,
                expected_registry_revision=core.registry.snapshot().revision, authorization=grant)
        finally:
            admin.end(grant)
        for receiver in ("synthetic-bot-a", "synthetic-bot-b", None):
            event = _Event("FriendMessage", message="/ygl sayusr direct " + COMMAND)
            event.platform, event.sender, event.conversation = "test-adapter", "synthetic-actor", "synthetic-dialog"
            event.extra = {"bot_self_id": "untrusted-extra"}
            if receiver is not None:
                event.get_self_id = lambda value=receiver: value
            admitted = ingress.make(event)
            assert admitted.bot_self_id == receiver
            row = {"ingress": receiver}
            rows.append(row)
            outcome = await core.invoke_command(owner, "direct", {"text": COMMAND}, ingress=admitted)
            document = outcome.result.document
            assert document is not None, (outcome.result.status, outcome.result.error, row)
            parts = [b.text for b in document.ordered_blocks if b.kind == "text"]
            assert len(parts) == len(document.ordered_blocks) and "\n".join(parts) == EXPECTED, parts
            observed = [json.loads(line) for line in (profile / "fixture-receiver.jsonl").read_text("utf8").splitlines()]
            assert len(observed) == len(rows)
            actual = observed[-1]
            assert row["owner"] == owner and row["sdk"] == row["projected"] == receiver
            assert row["bound_scope"] == row["wire_receiver"] == receiver
            assert row["receiver_in_frame"] == (receiver is not None)
            assert actual["source"] == source_digest and actual["event_id"] == row["event_id"]
            assert actual["adapter"] == event.platform and actual["socket"] == ""
            assert actual["event_receiver"] == actual["bot_receiver"] == (receiver or "")
            row.update(verified_business=parts, worker=actual)
    files = ("adapters/astrbot/runtime.py", "services/core_runtime.py", "services/module_services.py",
             "core/context_issuer.py", "core/contracts/contexts.py", "yomihime_game_link_sdk/contexts.py",
             "yomihime_game_link_sdk/version.py")
    return dict(package=args.sha256, worker=binding[2], snapshot=binding[4], members=len(members),
                core_source_sha256={name: digest(args.core / name) for name in files}, cases=rows)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker-probe"]:
        worker_probe(*sys.argv[2:])
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--core", type=Path, required=True)
        parser.add_argument("--package", type=Path, required=True)
        parser.add_argument("--sha256", required=True)
        parser.add_argument("--work-root", type=Path)
        parser.add_argument("--output", type=Path, required=True)
        args = parser.parse_args()
        args.core, args.package = args.core.resolve(), args.package.resolve()
        with tempfile.TemporaryDirectory(prefix="receiver-contract-", dir=args.work_root) as tmp:
            receipt = asyncio.run(verify(args, Path(tmp).resolve()))
        args.output.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf8")
