"""Verify Core command identity through AstrBot ingress or module restart.

Uses Core's synthetic AstrBot event and a private extension directory. The
receiver comes solely from the event's adapter accessor. No host or account
service is contacted. The worker observer records only synthetic bot identities.
"""

import asyncio
from contextlib import AsyncExitStack, contextmanager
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

from contracts.cli import current_command
from contracts.delivery.player_delivery_contract import (
    ROOT, check, check_command_frames, command_port, private_text,
)
from contracts.mys.mys_package_session_fixture import ACCOUNT, COOKIE, UID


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
        return await original_spawn(exe, *current_command(), "--worker-probe",
                                    str(archive), str(source), str(data), **kwargs)

    ingress = _AstrBotMessageIngress(object(), _MessageReceipts(), lambda *_: False)
    transport = _IdleTransport()
    key = secrets.token_bytes(32)
    typed = hasattr(sdk, "CommandReply")
    if typed:
        context, port, cards = command_port(ingress, lambda: core.accepting)
    else:
        context, port, cards = None, _MessagePort(), None
    core = CoreRuntime(database=work / "core.sqlite", extension_root=work / "extensions",
                       file_root=work / "files", secret_root=work / "secret",
                       secret_codec=AESGCMSecretCodec(SimpleNamespace(get_key=lambda: key)),
                       http_transport=transport, renderer=_Renderer(), message_port=port,
                       command_card_renderer=cards,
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
            assert actual.get("ordered_reply", False) is typed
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
            event = _Event("FriendMessage", context=context, message="/ygl sayusr direct " + COMMAND)
            event.platform, event.sender, event.conversation = "test-adapter", "synthetic-actor", "synthetic-dialog"
            event.extra = {"bot_self_id": "untrusted-extra"}
            if receiver is not None:
                event.get_self_id = lambda value=receiver: value
            admitted = ingress.make(event)
            assert admitted.bot_self_id == receiver
            row = {"ingress": receiver}
            rows.append(row)
            before = len(context.calls) if typed else 0
            outcome = await core.invoke_command(owner, "direct", {"text": COMMAND}, ingress=admitted)
            if typed:
                assert outcome.result.status.value == "success", (outcome.result.error, row)
                check_command_frames(outcome, context.calls[before:], event.conversation, adapter=event.platform)
                (frame,) = outcome.result.command_reply.frames
                assert all(part.kind == "text" for part in frame)
                parts = [part.data for part in frame]
            else:
                document = outcome.result.document
                assert document is not None, (outcome.result.status, outcome.result.error, row)
                parts = [b.text for b in document.ordered_blocks if b.kind == "text"]
                assert len(parts) == len(document.ordered_blocks)
            assert "\n".join(parts) == EXPECTED, parts
            observed = [json.loads(line) for line in (profile / "fixture-receiver.jsonl").read_text("utf8").splitlines()]
            assert len(observed) == len(rows)
            actual = observed[-1]
            assert row["owner"] == owner and row["sdk"] == row["projected"] == receiver
            assert row["bound_scope"] == row["wire_receiver"] == receiver
            assert row["receiver_in_frame"] == (receiver is not None)
            assert actual["source"] == source_digest and actual["event_id"] == row["event_id"]
            # Only an ordered command with an authenticated receiver binds a connection.
            assert actual["adapter"] == event.platform
            assert actual["socket"] == (event.platform if typed and receiver else "")
            assert actual["event_receiver"] == actual["bot_receiver"] == (receiver or "")
            row.update(verified_business=parts, worker=actual)
    files = ("adapters/astrbot/runtime.py", "services/core_runtime.py", "services/module_services.py",
             "core/context_issuer.py", "core/contracts/contexts.py", "yomihime_game_link_sdk/contexts.py",
             "yomihime_game_link_sdk/version.py")
    return dict(package=args.sha256, worker=binding[2], snapshot=binding[4], members=len(members),
                core_source_sha256={name: digest(args.core / name) for name in files}, cases=rows)


@contextmanager
def observe_handler(entries):
    """Record identity at the packaged Command.invoke entry without changing dispatch."""
    from sayu_loader.sayu.module import Command

    code = Command.invoke.__code__
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code is code:
            handler = frame.f_locals["self"]
            value = (handler, handler.module, handler.module.revision)
            if value not in entries:
                entries.append(value)

    sys.setprofile(observe)
    try:
        yield
    finally:
        sys.setprofile(previous)


class RestartScenario:
    account = ACCOUNT
    token = COOKIE
    overseas = True
    payload = {}

    def test_plugin(self, generation):
        return generation / "source"

    async def check_restart(self, command, enable, login, binding, digest):
        before, disabled, after = [], [], []
        with observe_handler(before):
            initial = await command("sr绑定UID " + UID)
        assert initial.status.value == "success" and len(before) == 1
        assert f"绑定UID{UID}成功" in private_text(initial)
        assert (await command("fixture-revoke")).status.value == "success"
        await enable(False)
        with observe_handler(disabled):
            try:
                await command("sr解绑UID " + UID)
            except PermissionError as denied:
                assert str(denied) == "module is disabled"
            else:
                raise AssertionError("Core admitted a disabled module")
        assert not disabled
        await enable(True)
        await login()
        with observe_handler(after):
            result = await command("sr解绑UID " + UID)
        assert len(after) == 1
        assert after[0][0] is before[0][0] and after[0][1] is before[0][1]
        assert after[0][2] > before[0][2]
        assert result.status.value == "success"
        assert f"删除UID{UID}成功" in private_text(result)
        return dict(package=digest, worker=binding[2], snapshot=binding[4],
                    initial_bind="success", disabled_invocations=len(disabled),
                    disabled_result="PermissionError: module is disabled", same_handler=True, same_module=True,
                    revisions=[before[0][2], after[0][2]], reauthorized=True,
                    after_restart=result.error.code.value if result.error else result.status.value)


def run_case(parser):
    if sys.argv[1:2] == ["--worker-probe"]:
        return worker_probe(*sys.argv[2:])

    modes = parser.add_subparsers(dest="check", required=True)
    receiver = modes.add_parser("receiver", help="Trace the adapter receiver to the plugin callback")
    restart = modes.add_parser("restart", help="Verify handler identity across disable and enable")
    for mode in (receiver, restart):
        mode.paths("core", "package", "output")
        mode.add_argument("--sha256", required=True)
    receiver.add_argument("--work-root", type=Path)
    restart.add_argument("--native", type=Path, required=True, help="original Star Rail session receipt")
    restart.add_argument("--current", action="store_true", help="Require the current pinned native receipt")
    args = parser.parse_args()
    if args.check == "receiver":
        args.core, args.package = args.core.resolve(), args.package.resolve()
        with tempfile.TemporaryDirectory(prefix="receiver-contract-", dir=args.work_root) as tmp:
            receipt = asyncio.run(verify(args, Path(tmp).resolve()))
    else:
        args.profile, args.source = "starrail", "sayu_player_os"
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            receipt = asyncio.run(check(args, Path(tmp), RestartScenario()))
    args.output.write_text(json.dumps(receipt, ensure_ascii=args.check == "restart", indent=2), encoding="utf8")
