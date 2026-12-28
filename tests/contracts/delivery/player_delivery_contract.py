"""Exercise the packaged account command in a real CoreRuntime with a loopback issuer."""

import argparse
import asyncio
from contextlib import AsyncExitStack, closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import runpy
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import ModuleType, SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

def private_text(result):
    """Read a single private text part from the actual command result."""
    assert result.status.value == "success" and result.privacy.value == "private"
    if hasattr(result, "command_reply"):
        assert result.document is None
        ((part,),) = result.command_reply.frames
        assert part.kind == "text" and isinstance(part.data, str)
        return part.data
    assert result.document.privacy.value == "private"
    (part,) = result.document.ordered_blocks
    return part.text


def check_command_frames(outcome, deliveries, actor):
    """Require the adapter event to contain the original frames in order."""
    result = outcome.result
    assert result.privacy.value == "private" and result.document is None
    assert outcome.output.status.value == "sent" and outcome.output.receipt is not None
    frames = result.command_reply.frames
    assert frames and len(deliveries) == len(frames)
    for frame, (target, message) in zip(frames, deliveries, strict=True):
        assert target == f"test-platform-1:FriendMessage:{actor}"
        assert all(p.kind in ("image", "text") for p in frame)
        assert list(message.chain) == [p.data for p in frame]


def account_tables(profile):
    """Compare every stored field locally, returning only row counts in reports."""
    snapshot = {}
    for db in [
        profile / "bindings.sqlite3",
        *sorted((profile / "orm").glob("*.sqlite3")),
    ]:
        if not db.is_file():
            continue
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            names = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            for name in ("bindings", "binding_extra", "gsuid", "gsuser", "gscache"):
                if name in names:
                    cursor = conn.execute(f"SELECT * FROM {name} ORDER BY rowid")
                    columns = [item[0] for item in cursor.description]
                    # The first account-table read may add a nullable schema
                    # column to a legacy UID binding. Compare its stored values.
                    rows = tuple(
                        tuple(
                            (key, value)
                            for key, value in zip(columns, row)
                            if value is not None
                        )
                        for row in cursor
                    )
                    if rows:
                        snapshot[(db.name, name)] = rows
    return snapshot


async def check_enrollment_errors(
    command, peer, valid, reply, profile, prefix, uid, cookie, card_path
):
    await command(prefix + "绑定UID " + uid)
    original = account_tables(profile)
    assert (
        sum(len(rows) for (_, table), rows in original.items() if table == "bindings")
        == 1
    )
    assert not any(table in ("gsuser", "gsuid", "gscache") for _, table in original)
    roles = valid["data"]["list"]
    cases = {
        "missing_code": {"data": {"list": roles}},
        "bare_array": roles,
        "boolean_code": {**valid, "retcode": False},
        "decimal_code": {**valid, "retcode": 0.0},
        "provider_error": {**valid, "retcode": -100},
    }
    observations = {}
    for label, payload in cases.items():
        reply["body"] = payload
        offset = len(peer.receipts)
        result = await command("core添加 " + cookie)
        calls = [(stage, path) for stage, path, _ in peer.receipts[offset:]]
        assert calls == [("material", card_path), ("resource", card_path)], label
        assert result.status.value == "error", label
        assert account_tables(profile) == original, label
        observations[label] = {
            "status": "error",
            "resource_reads": 1,
            "new_account_rows": 0,
        }
    reply["body"] = valid
    offset = len(peer.receipts)
    result = await command("core添加 " + cookie)
    assert [(s, p) for s, p, _ in peer.receipts[offset:]] == [
        ("material", card_path),
        ("resource", card_path),
    ]
    assert result.status.value == "success"
    assert [b.kind for b in result.document.ordered_blocks] == ["image"]
    stored = account_tables(profile)
    assert (
        sum(len(rows) for (_, table), rows in stored.items() if table == "gsuser") == 1
    )
    return {
        "rejected": observations,
        "valid_control": {"status": "success", "credential_rows": 1},
    }


@contextmanager
def observe_worker_ready(callback):
    """Watch the real protocol boundary without profiling every import and SQL call."""
    if callback is None:
        yield
        return
    monitor = sys.monitoring
    tool = monitor.PROFILER_ID

    def started(code, offset):
        if code.co_name != "send":
            return monitor.DISABLE
        frame = sys._getframe(1)
        if frame.f_globals.get("__name__") != "__main__":
            return monitor.DISABLE
        if frame.f_locals["message"].get("ready") is True:
            monitor.set_events(tool, 0)
            callback()

    monitor.use_tool_id(tool, "offline worker ready")
    try:
        monitor.register_callback(tool, monitor.events.PY_START, started)
        monitor.set_events(tool, monitor.events.PY_START)
        yield
    finally:
        monitor.set_events(tool, 0)
        monitor.register_callback(tool, monitor.events.PY_START, None)
        monitor.free_tool_id(tool)


def offline_worker(archive, source, data, *, on_ready=None):
    """The business worker and its resource process cannot connect to a network."""
    sys.path.insert(0, archive)
    from worker_storage import install_offline_guard

    launch = subprocess.Popen

    class Broker(launch):
        def __init__(self, argv, **kwargs):
            if argv[:3] != [sys.executable, "-IB", "-c"] or argv[4:] != [archive]:
                raise PermissionError("unexpected child process in the account fixture")
            prelude = (
                "import sys;sys.path.insert(0,sys.argv[1]);"
                "from worker_storage import install_offline_guard;install_offline_guard();"
            )
            super().__init__([*argv[:3], prelude + argv[3], archive], **kwargs)

    install_offline_guard()
    sys.argv = [archive, source, data]
    with patch.object(subprocess, "Popen", Broker), observe_worker_ready(on_ready):
        runpy.run_path(archive, run_name="__main__")


def add_core_archive_options(parser):
    parser.add_argument("--core-archive", type=Path, help="Run Core and its SDK from this frozen ZIP")
    parser.add_argument("--core-archive-sha256", help="Expected SHA-256 of the complete Core ZIP")


def add_paired_options(parser, *, require_commit=False):
    add_core_archive_options(parser)
    parser.add_argument("--core-commit", required=require_commit)
    parser.add_argument("--current", action="store_true", help="Require the current pinned native receipt")


def core_test_root(args, root):
    checkout = args.core.resolve()
    archive = getattr(args, "core_archive", None)
    expected = getattr(args, "core_archive_sha256", None)
    if archive is None and expected is None:
        return checkout
    if not archive or not expected or not getattr(args, "core_commit", None):
        raise ValueError("packaged Core requires its archive, SHA-256 and reference commit")
    # Hash and extract the same open file, using the paired Core's own manifest verifier.
    with archive.open("rb") as stream:
        if sha256(stream.read()).hexdigest() != expected:
            raise ValueError("Core archive SHA-256 mismatch")
        stream.seek(0)
        scripts = checkout / "scripts"
        sys.path.insert(0, str(scripts))
        try:
            verifier = runpy.run_path(str(scripts / "repository_archive.py"))
            verifier["repository_files"](stream)
        finally:
            sys.path.remove(str(scripts))
        stream.seek(0)
        package = root / "core"
        package.mkdir()
        with ZipFile(stream) as frozen:
            if json.loads(frozen.read("BUILD.json"))["source_commit"] != args.core_commit:
                raise ValueError("Core archive commit differs from the fixture checkout")
            frozen.extractall(package)
    # The release omits the controlled issuer and adapter fixtures.
    shutil.copytree(
        checkout / "tests", package / "tests", ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
    )
    # The adapter event fixture imports these build helpers for its own test module.
    for name in ("build_release.py", "build_dashboard_zip.py", "release_envelope.py"):
        target = package / "scripts" / name
        if not target.exists():
            shutil.copyfile(scripts / name, target)
    # The current build helper reads Vite's path map at import time. It is a
    # test-only build input, never an overlay on a packaged Core resource.
    asset_map = Path("pages/frontend/src/asset-paths.json")
    if (checkout / asset_map).is_file() and not (package / asset_map).exists():
        (package / asset_map).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(checkout / asset_map, package / asset_map)
    return package


def observe_read_reuse(stack):
    """Observe the bound SDK without replacing its authorization decision."""
    from ygl_test_subject.services.module_services import _BoundHttp

    approved = []
    original = _BoundHttp.can_reuse_player_read

    async def checked(http, request, *, expected):
        allowed = await original(http, request, expected=expected)
        approved.append(allowed)
        return allowed

    stack.enter_context(patch.object(_BoundHttp, "can_reuse_player_read", checked))
    return approved


async def check(args, root, scenario=None):
    core_root = core_test_root(args, root)
    sys.path[:0] = [str(core_root), str(ROOT / "scripts")]
    import tests  # The reference checkout's canonical SDK aliases.
    from tests.fixtures.player_delivery import player_peer
    from tests.host.test_astrbot_runtime import _Event
    from tests.services.test_admin_operations import _MessagePort, _Renderer
    from ygl_test_subject.adapters.astrbot.runtime import (
        _AstrBotMessageIngress,
        _MessageReceipts,
    )
    from ygl_test_subject.core.contracts.administration import AdminOperation
    from ygl_test_subject.extensions.hot_update_protocol import (
        b05_manifest_bytes,
        parse_package_manifest,
        parse_release,
    )
    from ygl_test_subject.infrastructure.http_transport import AioHttpTransport
    from ygl_test_subject.infrastructure.secret_codec import AESGCMSecretCodec
    from ygl_test_subject.services.core_runtime import CoreRuntime
    from ygl_test_subject.services.player_source import (
        PlayerReadPolicy,
        PlayerRoleQuery,
    )
    from ygl_test_subject.services.player_delivery import PlayerDelivery
    import yomihime_game_link_sdk as sdk
    from contracts.mys.mys_package_session_fixture import ACCOUNT, COOKIE, UID, account_response

    UID = getattr(scenario, "test_uid", UID)

    for component in (tests, sdk, sys.modules[CoreRuntime.__module__]):
        assert Path(component.__file__).resolve().is_relative_to(core_root)
    package = args.package.resolve()
    digest = sha256(package.read_bytes()).hexdigest()
    assert digest == args.sha256
    route = {"genshin": "sayugs", "starrail": "sayusr", "waves":"sayuww"}[args.profile]
    prefix = {"genshin": "gs", "starrail": "sr", "waves":"ww"}[args.profile]
    owner = "sayu_loader/" + route
    with ZipFile(package) as z:
        for item in parse_release(z.read("release.json"))["files"]:
            assert sha256(z.read(item["path"])).hexdigest() == item["sha256"]
        manifest = json.loads(
            b05_manifest_bytes(
                parse_package_manifest(
                    z.read("packages/sayu_loader/yomihime.manifest.json"),
                    host_install=True,
                )
            )
        )
        z.extractall(root / "package")
    sys.path.insert(0, str(root / "package/packages"))
    sys.modules["sayu_loader._api_v2"] = sdk
    from sayu_loader.sayu import module as loader

    state = ModuleType("sayu_player_fixture_state")
    state.capability = getattr(scenario,"capability","account")
    state.key = args.profile
    state.observe_result = getattr(scenario, "observe_result", None)
    state.identities = {}
    sys.modules[state.__name__] = state
    binding = loader.WORKERS[state.key]
    for filename, expected in (binding[1:3], binding[3:5]):
        assert sha256(Path(filename).read_bytes()).hexdigest() == expected
    profile = getattr(scenario, "profile", None) or root / "profile"
    loader.WORKERS[state.key] = (*binding[:-1], str(profile))
    extension = root / "extensions/sayu_loader"
    extension.mkdir(parents=True)
    (spec,) = (m for m in manifest["modules"] if m["route"] == route)
    manifest["modules"] = [spec]
    manifest["module_order"] = [spec["module_id"]]
    spec["factory_entry"] = "account_module:Factory"
    from ygl_test_subject.extensions.disk_manifest import parse_manifest

    parse_manifest(json.dumps(manifest).encode())
    (extension / "yomihime.manifest.json").write_text(json.dumps(manifest), "utf8")
    shutil.copyfile(
        ROOT / "tests/player_fixture/account_module.py", extension / "account_module.py"
    )
    overseas = getattr(scenario,"overseas",True)
    host = "bbs-api-os.hoyolab.com" if overseas else "api-takumi-record.mihoyo.com"
    role_path = ("/game_record/" if overseas else "/game_record/app/") + (
        "genshin/api/dailyNote" if prefix == "gs" else "hkrpg/api/note"
    )
    role_path = getattr(scenario, "role_path", role_path)
    card_path = "/game_record/card/wapi/getGameRecordCard"
    region = "os_usa" if prefix == "gs" else "prod_official_usa"
    if scenario is not None and (not hasattr(scenario, "player_policy") or hasattr(scenario, "test_uid")):
        ACCOUNT, COOKIE = scenario.account, scenario.token
        if not overseas:
            region = "cn_gf01" if prefix == "gs" else "prod_gf_cn"
    if hasattr(scenario, "player_policy"):
        policy = scenario.player_policy(owner)
    else:
        policy_options = {}
        if getattr(scenario, "additional", ()) and scenario.allowed:
            from ygl_test_subject.services.player_source import PlayerRoleResource

            from ygl_test_subject.services.player_source import PlayerRoleBody

            policy_options["additional_roles"] = tuple(
                PlayerRoleResource(
                    case.role_path, case.role_query(region),
                    PlayerRoleBody(next(iter(case.role_json), None))
                    if getattr(case, "role_json", None) is not None else None,
                ) for case in scenario.additional
            )
        if getattr(scenario, "role_json", None) is not None:
            from ygl_test_subject.services.player_source import PlayerRoleBody

            policy_options["role_body"] = PlayerRoleBody(next(iter(scenario.role_json), None))
        policy = PlayerReadPolicy(
            owner,
            args.source,
            host,
            role_path,
            "account",
            scenario.role_query(region) if hasattr(scenario, "role_query")
            else PlayerRoleQuery("role_id", "server", (region,)),
            PlayerDelivery(
                card_path, cookie_names=("account_id", "cookie_token"), proof_header="DS",
                **(scenario.delivery_options() if hasattr(scenario, "delivery_options") else {}),
            ),
            **policy_options,
        )
    cookie = f"account_id={ACCOUNT};cookie_token={COOKIE}"
    raw = args.native.read_bytes()
    native = json.loads(raw)
    from contracts.support.reference import COMMIT, MANIFEST_BLOBS, verified_cases
    from contracts.support.native_contract import REFERENCE_COMMIT

    requested = COMMIT if getattr(args, "current", False) else REFERENCE_COMMIT
    reference = getattr(scenario, "native_reference", requested)
    if requested == COMMIT or reference == COMMIT:
        verified_cases(raw, args.profile)
    counts = {REFERENCE_COMMIT: 1592, COMMIT: MANIFEST_BLOBS}
    assert native["reference"] == reference
    assert native["snapshot"] == binding[4]
    assert native["verified_blobs"] == native["manifest_blobs"] == counts[reference]
    oracle = {case["case"]: case for case in native["cases"]}

    def credentials():
        rows = []
        for actor, identity in state.identities.items():
            user, adapter = identity["actor_id"], identity["adapter_id"]
            db_key = sha256(
                json.dumps([adapter, user], ensure_ascii=True).encode()
            ).hexdigest()
            db = root / "profile/orm" / (db_key + ".sqlite3")
            if not db.exists():
                continue
            from contextlib import closing

            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
                column = "uid" if prefix == "gs" else "sr_uid"
                for entry in conn.execute(
                    f"SELECT user_id, bot_id, {column}, mys_id, cookie FROM gsuser"
                ):
                    assert entry[:2] == (user, adapter)
                    rows.append(
                        [
                            actor.rsplit(":", 1)[-1],
                            entry[2],
                            entry[3] == ACCOUNT and entry[4] == cookie,
                        ]
                    )
        return rows

    enrollment_reply = {}

    def game_response(path, query):
        record = next(
            (case for case in getattr(scenario, "additional", ()) if case.role_path == path),
            scenario,
        )
        expected = (
            {"uid": ACCOUNT}
            if path == card_path
            else {**dict(zip(getattr(record, "role_keys", ("role_id", "server")), (UID, region))),
                  **dict(getattr(record, "role_arguments", ()))}
        )
        if path == getattr(record, "role_path", role_path) and getattr(record, "role_json", None) is not None:
            expected = {}
        assert path in (card_path, getattr(record, "role_path", role_path)) and query == expected
        if "body" in enrollment_reply:
            assert path == card_path
            return enrollment_reply["body"]
        if hasattr(record, "resource_body"):
            return record.resource_body(path)
        return (
            scenario.payload
            if scenario is not None
            else account_response(path, args.profile)
        )

    def material(target):
        assert target["account"] == ACCOUNT
        assert target["credential_sha256"] == sha256(cookie.encode()).hexdigest()
        return {"account_id": ACCOUNT, "cookie_token": COOKIE}, secrets.token_urlsafe(
            32
        )

    async def source_health(module, source):
        assert module == owner
        return sdk.CapabilityHealth(sdk.HealthStatus.AVAILABLE)

    spawn = asyncio.create_subprocess_exec

    async def guarded(exe, flag1, flag2, archive, source, data, **kwargs):
        assert (flag1, flag2) == ("-I", "-B")
        assert sha256(Path(archive).read_bytes()).hexdigest() == binding[2]
        if hasattr(scenario, "test_plugin"):
            source = scenario.test_plugin(Path(source).parent)
        return await spawn(
            exe,
            "-IB",
            "-X",
            "utf8",
            getattr(scenario, "worker_script", __file__),
            "--worker-child",
            str(archive),
            str(source),
            str(data),
            **kwargs,
        )

    ingress = _AstrBotMessageIngress(object(), _MessageReceipts(), lambda *_: False)
    async with AsyncExitStack() as stack:
        if hasattr(scenario, "watch_peer"):
            scenario.watch_peer(stack, core_root)
        stack.enter_context(patch.object(asyncio, "create_subprocess_exec", guarded))
        peer = await stack.enter_async_context(
            scenario.external_peer(policy) if hasattr(scenario,"external_peer")
            else player_peer(
                policy, reply=game_response, material=material,
                configure_app=getattr(scenario, "configure_app", None),
            )
        )
        # Every configured source still goes through Core's own issuer validation.
        approved_peers = getattr(scenario, "approved_peers", (peer,))
        peers_by_source = {p.config.policy.source_id: p for p in approved_peers}
        assert len(peers_by_source) == len(approved_peers)
        transport = AioHttpTransport()
        stack.push_async_callback(transport.close)
        key = secrets.token_bytes(32)
        context = cards = None
        port = getattr(scenario, "message_port", _MessagePort())
        typed = hasattr(sdk, "CommandReply")
        if typed or getattr(scenario, "command_images", False):
            from tests.host.test_astrbot_runtime import _Context, _MessageChain
            from ygl_test_subject.adapters.astrbot.message_port import AstrBotMessagePort
            from ygl_test_subject.presentation.command_card import CommandCardRenderer
            from ygl_test_subject.yomihime_game_link_sdk.contexts import InvocationOrigin

            context = _Context()
            if scenario is not None:
                scenario.deliveries = context.calls
            cards = CommandCardRenderer()
            port = AstrBotMessagePort(
                context, image_factory=bytes, plain_factory=str, chain_factory=_MessageChain,
                command_current=lambda value: core.accepting and ingress.validate(InvocationOrigin.COMMAND, value),
            )
        core = CoreRuntime(
            database=root / "db.sqlite",
            extension_root=root / "extensions",
            file_root=root / "files",
            secret_root=root / "secrets",
            secret_codec=AESGCMSecretCodec(SimpleNamespace(get_key=lambda: key)),
            http_transport=transport,
            renderer=scenario.renderer() if hasattr(scenario, "renderer") else _Renderer(),
            message_port=port,
            command_card_renderer=cards,
            source_health=source_health,
            display_limits=sdk.DisplayLimits(2, 4096),
            admin_context_validator=lambda *_: False,
            host_ingress_validator=ingress.validate,
            host_message_current_validator=ingress.current,
            config_principal_id="fixture",
            identity_namespace="fixture",
            pump_interval=3600,
            cleanup_timeout=10,
            managed_module_owners={owner},
            player_issuers=tuple(p.config for p in approved_peers),
            player_read_policies=tuple(p.config.policy for p in approved_peers),
        )
        await core.start()
        stack.push_async_callback(core.close, timeout=15)
        source = core.admin_authorization.register_source(
            "player-fixture",
            resources=core.admin_operations.module_resources(),
            operations={AdminOperation.SET_ENABLED},
        )
        async def enable(enabled):
            request = object()
            proof = source.issue(
                subject="synthetic",
                request=request,
                expiry=time.time() + 60,
                operations=source.operations,
                resources=source.resources,
                live=lambda actual: actual is request,
            )
            try:
                await core.admin_operations.set_enabled(
                    None,
                    owner,
                    enabled,
                    expected_registry_revision=core.registry.snapshot().revision,
                    authorization=proof,
                )
            finally:
                source.end(proof)

        await enable(True)

        async def command(
            text, who="alice", *, capability=state.capability, bot_self_id=None
        ):
            event = _Event("FriendMessage", context=context, message="/ygl " + route + " " + capability)
            event.sender = event.conversation = who
            if bot_self_id is not None:
                event.get_self_id = lambda: bot_self_id
            before = len(context.calls) if typed else 0
            outcome = await core.invoke_command(
                owner, capability, {"text": text}, ingress=ingress.make(event)
            )
            if typed and getattr(outcome.result, "command_reply", None) is not None:
                check_command_frames(outcome, context.calls[before:], who)
            if hasattr(scenario, "observe_route"):
                scenario.observe_route(outcome)
            return outcome.result

        async def login(source_id=None):
            selected = peers_by_source[source_id] if source_id is not None else peer
            begin = "fixture-begin" if source_id is None else "fixture-begin " + source_id
            assert (await command(begin)).status.value == "success"
            if hasattr(scenario, "confirm"):
                state.code = scenario.confirm(selected,state.session)
            else:
                state.code = selected.confirm(
                    state.session, ACCOUNT, cookie.encode(), role=UID, region=region
                )
            assert (await command("fixture-confirm")).status.value == "success"

        await login(getattr(scenario, "initial_login_source", None))
        if getattr(scenario, "check_restart", None):
            return await scenario.check_restart(command, enable, login, binding, digest)
        if scenario is not None:
            return await scenario.observe(command, peer, binding, digest)
        if getattr(args, "check_enrollment_errors", False):
            checks = await check_enrollment_errors(
                command,
                peer,
                account_response(card_path, args.profile),
                enrollment_reply,
                root / "profile",
                prefix,
                UID,
                cookie,
                card_path,
            )
            return {
                "package": digest,
                "profile": args.profile,
                "worker": binding[2],
                "snapshot": binding[4],
                **checks,
            }
        steps = {}
        for case, who, text in [
            ("bind", "alice", prefix + "绑定UID " + UID),
            ("wrong_cookie", "alice", "core添加 " + cookie + "-unattested"),
            ("intake", "alice", "core添加 " + cookie),
            ("status", "alice", prefix + "当前状态"),
            ("other", "bob", prefix + "当前状态"),
        ]:
            before = len(peer.receipts)
            result = await command(text, who)
            blocks = getattr(result.document, "ordered_blocks", ())
            texts = []
            for block in blocks:
                if isinstance(block, sdk.TextBlock):
                    texts.append(block.text)
                elif isinstance(block, sdk.TableBlock):
                    texts += [
                        *block.columns,
                        *(str(cell) for row in block.rows for cell in row),
                    ]
            assert COOKIE not in repr(result) and cookie not in repr(result)
            steps[case] = dict(
                status=result.status.value,
                text=texts,
                block_kinds=[b.kind for b in blocks],
                http=peer.receipts[before:],
                credential_rows=credentials(),
            )
        expected_row = [["alice", UID, True]]
        assert (
            steps["wrong_cookie"]["status"] == "error"
            and not steps["wrong_cookie"]["http"]
        )
        assert steps["wrong_cookie"]["credential_rows"] == []
        assert (
            steps["intake"]["block_kinds"] == ["image"]
            and steps["intake"]["status"] == "success"
        )
        assert (
            steps["intake"]["credential_rows"]
            == steps["other"]["credential_rows"]
            == expected_row
        )
        assert oracle["cookie"]["state"]["credential_rows"] == [["A", UID, True]]
        assert not steps["other"]["http"] and "还没有绑定过uid" in "".join(
            steps["other"]["text"]
        )
        for label, native_label in (("intake", "cookie"), ("status", "status")):
            received = [row for row in steps[label]["http"] if row[0] == "resource"]
            (reference,) = oracle[native_label]["http_details"]
            assert reference["method"] == "GET" and reference["host"] == host
            assert reference["synthetic_cookie"] and reference["account_matched"]
            assert reference["proof_present"] and reference["cookie_names"] == [
                "account_id",
                "cookie_token",
            ]
            if label == "status" and not received and args.profile == "starrail":
                assert steps[label]["status"] == "error"
                continue
            (observed,) = received
            assert (
                observed[1] == reference["path"]
                and dict(observed[2]) == reference["query"]
            )
            if label == "status":
                expected = "".join(
                    p["text"] for p in oracle["status"]["parts"] if "text" in p
                )
                assert (
                    "".join(steps[label]["text"]).strip()
                    == expected.replace("\n", "").strip()
                )
        assert (await command("fixture-revoke")).status.value == "success"
        before = len(peer.receipts)
        after = await command(prefix + "当前状态")
        assert len(peer.receipts) == before and after.status.value == "error"
        return dict(
            package=digest,
            profile=args.profile,
            worker=binding[2],
            snapshot=binding[4],
            steps=steps,
            after_revocation=after.status.value,
        )


def main():
    if sys.argv[1:2] == ["--worker-child"]:
        offline_worker(*sys.argv[2:])
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=("genshin", "starrail"), required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument(
        "--native",
        type=Path,
        required=True,
        help="Original package's mys-session oracle",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--check-enrollment-errors",
        action="store_true",
        help="Verify rejected provider response formats and a valid control in a fresh profile",
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="sayu-core-test-", dir=Path.cwd()) as tmp:
        result = asyncio.run(check(args, Path(tmp)))
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), "utf8")


if __name__ == "__main__":
    main()
