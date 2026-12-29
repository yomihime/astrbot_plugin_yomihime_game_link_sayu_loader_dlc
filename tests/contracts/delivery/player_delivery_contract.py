"""Exercise the packaged account command in a real CoreRuntime with a loopback issuer."""

import asyncio
from contextlib import AsyncExitStack, closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import runpy
import secrets
import shutil
import sqlite3
import sys
import tempfile
from types import ModuleType
from unittest.mock import patch

from contracts.cli import case_command
from contracts.support.host_fixture import (
    check_command_frames, check_private_image, command_port, core_test_root, delivery_core,
    document_lines, module_switch, owner_database, single_route,
)

ROOT = Path(__file__).resolve().parents[3]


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
    check_private_image(result)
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
    from contracts.support.runtime_fixture import offline_broker

    sys.path.insert(0, archive)
    from worker_storage import install_offline_guard

    install_offline_guard()
    sys.argv = [archive, source, data]
    with offline_broker(archive), observe_worker_ready(on_ready):
        runpy.run_path(archive, run_name="__main__")


def add_core_archive_options(parser):
    parser.add_argument("--core-archive", type=Path, help="Run Core and its SDK from this frozen ZIP")
    parser.add_argument("--core-archive-sha256", help="Expected SHA-256 of the complete Core ZIP")


def add_paired_options(parser, *, require_commit=False):
    add_core_archive_options(parser)
    parser.add_argument("--core-commit", required=require_commit)
    parser.add_argument("--current", action="store_true", help="Require the current pinned native receipt")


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
    from tests.services.test_admin_operations import _Renderer
    from ygl_test_subject.adapters.astrbot.runtime import (
        _AstrBotMessageIngress,
        _MessageReceipts,
    )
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
    binding, route, extension, _ = single_route(
        args, root, sdk, args.profile, "account_module", profile=getattr(scenario, "profile", None)
    )
    prefix = {"genshin": "gs", "starrail": "sr", "waves": "ww"}[args.profile]
    digest = args.sha256
    owner = "sayu_loader/" + route

    state = ModuleType("sayu_player_fixture_state")
    state.capability = getattr(scenario,"capability","account")
    state.key = args.profile
    state.observe_result = getattr(scenario, "observe_result", None)
    state.identities = {}
    sys.modules[state.__name__] = state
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
    from contracts.support.reference import COMMIT, verified_receipt, verify_source
    from contracts.support.native_contract import REFERENCE_COMMIT

    requested = COMMIT if getattr(args, "current", False) else REFERENCE_COMMIT
    reference = getattr(scenario, "native_reference", requested)
    if requested == COMMIT or reference == COMMIT:
        native = verified_receipt(raw, args.profile, current=True)
        assert native["snapshot"] == binding[4]
    else:
        native = json.loads(raw)
        verify_source(native, binding[4], current=False)
    assert native["reference"] == reference
    oracle = {case["case"]: case for case in native["cases"]}

    def credentials():
        rows = []
        for actor, identity in state.identities.items():
            db, user, adapter = owner_database(root / "profile", identity)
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
            *getattr(scenario, "worker_command", case_command("delivery", "player_delivery")),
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
        typed = hasattr(sdk, "CommandReply")
        context, port, cards = command_port(ingress, lambda: core.accepting, scenario=scenario)
        core = delivery_core(
            stack, root, ingress, owner,
            renderer=scenario.renderer() if hasattr(scenario, "renderer") else _Renderer(),
            message_port=port,
            command_card_renderer=cards,
            source_health=source_health,
            player_issuers=tuple(p.config for p in approved_peers),
            player_read_policies=tuple(p.config.policy for p in approved_peers),
        )
        await core.start()
        stack.push_async_callback(core.close, timeout=15)
        change = module_switch(core, "player-fixture", subject="synthetic")

        async def enable(enabled):
            await change(owner, enabled)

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
            if typed:
                if result.status.value == "success":
                    assert result.command_reply is not None
                frames = result.command_reply.frames if result.command_reply else ()
                blocks = [part for frame in frames for part in frame]
                texts = [part.data for part in blocks if part.kind == "text"]
            else:
                blocks = getattr(result.document, "ordered_blocks", ())
                texts = document_lines(result.document)
            if case == "intake":
                check_private_image(result)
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
                if typed:
                    assert steps[label]["text"] == [expected]
                else:
                    assert "".join(steps[label]["text"]).strip() == expected.replace("\n", "").strip()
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


def run_case(parser):
    if sys.argv[1:2] == ["--worker-child"]:
        offline_worker(*sys.argv[2:])
        return
    parser.paths("core", "package")
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=("genshin", "starrail"), required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument(
        "--native",
        type=Path,
        required=True,
        help="Original package's mys-session oracle",
    )
    parser.paths("output")
    parser.add_argument(
        "--check-enrollment-errors",
        action="store_true",
        help="Verify rejected provider response formats and a valid control in a fresh profile",
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="sayu-core-test-", dir=Path.cwd()) as tmp:
        result = asyncio.run(check(args, Path(tmp)))
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), "utf8")
