"""Compare owner snapshots and stored credentials across transactions and process restarts."""

import asyncio
import hashlib
import json
import os
import runpy
import sqlite3
import sys
import tempfile
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

from contracts.cli import observe_child
from contracts.support.native_contract import ROOT, offline
from contracts.support.reference import COMMIT as REFERENCE_COMMIT, REFERENCE, copy_reference

ACTOR, ADAPTER = "reader", "fixture"
EXPECTED = [
    ["000000001", "000000003"],
    ["000000001", "000000003"],
    ["000000001", "000000003"],
    ["000000002", "000000004"],
]


def observe_phases(args, root, worker, phases, *, selector, timeout, flags=(), verified=False,
                   native_python=sys.executable):
    """Keep a private database per side, reopening it from a clean process each time."""
    for side, exe in (("native", native_python), ("loader", args.loader_python.resolve())):
        work = root / side
        work.mkdir(exist_ok=True)
        env = {k: v for k, v in os.environ.items() if k.upper() in {"WINDIR", "SYSTEMROOT", "LANG"}}
        env.update(TMP=str(work), TEMP=str(work), TMPDIR=str(work))
        options = ("--worker-sha256", args.worker_sha256, "--loader-python", exe) if verified else flags
        reports = []
        for phase in phases or (None,):
            stage = ("--phase", phase) if phase is not None else ()
            report = observe_child(
                exe, selector, side, "--worker", worker.resolve(), *stage, *options,
                output=root / f"{side}-{phase}.json", cwd=work, timeout=timeout, env=env,
            )
            reports.append({"phase": phase, **report} if verified else report)
        yield side, reports


async def setup_bindings(worker, package="Example", prefix="ex", *, directory="data", migrate=True):
    sys.path.insert(0, str(worker))
    from plugin_runtime import PluginRuntime
    from sayu_compat import install
    from service_settings import management_scope

    work = Path.cwd()
    data = work / directory
    data.mkdir(exist_ok=True)
    install(package, prefix, data, source_root=work)
    runtime = PluginRuntime(data)
    runtime.install(work, package)
    if migrate:
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
    return runtime


async def native_table(table, create):
    sys.path.insert(0, str(Path.cwd()))
    from gsuid_core.utils.database import base_models, models

    await base_models.init_database()
    model = getattr(models, table)
    if create:
        async with base_models.engine.begin() as conn:
            await conn.run_sync(model.__table__.create, checkfirst=True)
    return base_models, model


async def observe(mode, worker, phase):
    work = Path.cwd()
    if mode == "native":
        base_models, GsBind = await native_table("GsBind", True)
        database, table = base_models.DB_PATH, "gsbind"
    else:
        # This path tests lazy creation, before the ORM migration hook runs.
        runtime = await setup_bindings(worker, "bindings_probe", "", migrate=False)
        from plugin_bindings import binding_scope
        from gsuid_core.utils.database.models import GsBind

        database, table = GsBind.path, "bindings"

    from gsuid_core.utils.database.api import get_uid

    gs_get_uid = runpy.run_path(str(work / "convert.py"))["get_uid"]
    ev = SimpleNamespace(text="", at=None, user_id=ACTOR, bot_id=ADAPTER, group_id=None)

    async def read():
        # The Genshin caller uses its original helper, Star Rail its public core helper.
        values = []
        for getter, args in (
            (gs_get_uid, (None, ev)),
            (get_uid, (None, ev, GsBind, "sr")),
        ):
            try:
                values.append(await getter(*args))
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                    raise
                values.append(exc.sqlite_errorname)
        return values

    def delivery(**kwargs):
        return (
            nullcontext()
            if mode == "native"
            else binding_scope(ACTOR, ADAPTER, True, **kwargs)
        )

    with delivery(writable=True, account_records=True):
        assert (
            await GsBind.full_insert_data(
                user_id=ACTOR,
                bot_id=ADAPTER,
                group_id="group",
                uid="_000000001__000000005_",
                sr_uid="_000000003__000000006_",
            )
            == 0
        )

    observations = []
    with closing(sqlite3.connect(database)) as writer, delivery():
        for finish in (writer.rollback, writer.commit):
            writer.execute("BEGIN IMMEDIATE")
            affected = writer.execute(
                f"UPDATE {table} SET uid=?,sr_uid=? WHERE user_id=? AND bot_id=?",
                ("_000000002__000000005_", "_000000004__000000006_", ACTOR, ADAPTER),
            )
            assert affected.rowcount == 1
            observations.append(await read())
            finish()
            observations.append(await read())
        for game, expected in ((None, ["000000002", "000000005"]), ("sr", ["000000004", "000000006"])):
            assert await GsBind.get_uid_list_by_game(ACTOR, ADAPTER, game) == expected
    if mode == "native":
        await base_models.engine.dispose()
    else:
        await runtime.stop()
    return observations


async def observe_user(side, worker, phase):
    if side == "native":
        base_models, GsUser = await native_table("GsUser", phase == "write")

        def owner(actor, adapter):
            return nullcontext()
    else:
        runtime = await setup_bindings(worker, "AccountProbe", "ap", directory="private")
        from plugin_bindings import binding_scope
        from gsuid_core.utils.database.models import GsUser

        def owner(actor, adapter):
            return binding_scope(
                actor, adapter, True, preferences=True, uid_write=True, account_records=True,
                subscription_event=("receiver", "message"),
            )

    seen = {}

    async def read(actor, adapter, uid, *, cookie=None, session=None):
        assert await GsUser.get_user_attr(actor, adapter, "uid") == uid
        assert await GsUser.get_user_cookie_by_user_id(actor, adapter) == cookie
        assert await GsUser.get_user_stoken_by_user_id(actor, adapter) == session
        try:
            missing = await GsUser.get_user_attr(
                actor, adapter, "fixture_missing_column"
            )
        except AttributeError:
            assert uid is not None
            unknown_attribute = "AttributeError"
        else:
            assert uid is None and missing is None
            unknown_attribute = "no_row"
        return {"stored_fields_matched": True, "unknown_attribute": unknown_attribute}

    roles = [
        ("first", "actor", "x", "101"),
        ("second", "actor", "x", "102"),
        ("other_actor", "other", "x", "103"),
        ("other_adapter", "actor", "y", "104"),
    ]
    if phase == "write":
        with owner("actor", "x"):
            seen["empty"] = await read("actor", "x", None)
            assert await GsUser.user_exists("101", "gs") is False
            assert await GsUser.cookie_validate("101", "gs") is True
        for name, actor, adapter, uid in roles:
            with owner(actor, adapter):
                await GsUser.full_insert_data(
                    user_id=actor,
                    bot_id=adapter,
                    uid=uid,
                    sr_uid="102" if name == "first" else None,
                    cookie="fixture-cookie-" + name,
                    stoken="fixture-session-" + name,
                )
        with owner("actor", "x"):
            assert await GsUser.user_exists("101", "gs") is True
            assert await GsUser.cookie_validate("101", "gs") is True
            assert await GsUser.mark_invalid("fixture-cookie-first", "expired") is True

    for name, actor, adapter, uid in (roles[0], roles[2], roles[3]):
        with owner(actor, adapter):
            seen[name] = await read(
                actor, adapter, uid, cookie="fixture-cookie-" + name, session="fixture-session-" + name,
            )
            # Native omits the adapter predicate in this particular overload.
            expected = "first" if side == "native" and name == "other_adapter" else name
            actual = await GsUser.get_user_attr_by_user_id(actor, "stoken")
            assert actual == "fixture-session-" + expected
            seen[name + "_implicit_adapter"] = expected
    with owner("actor", "x"):
        assert await GsUser.cookie_validate("101", "gs") is False
        seen["expired_first_still_selected"] = True
        # The same role number belongs to different rows in the two games.
        for game, role in ((None, "second"), ("gs", "second"), ("sr", "first")):
            row = await GsUser.select_data_by_uid("102", game)
            assert row.uid == ("101" if game == "sr" else "102")
            assert await GsUser.get_user_attr_by_uid("102", "bot_id", game) == "x"
            cookie = await GsUser.get_user_cookie_by_uid("102", game)
            session = await GsUser.get_user_stoken_by_uid("102", game)
            assert (cookie, session) == (
                "fixture-cookie-" + role,
                "fixture-session-" + role,
            )
        for method in (
            GsUser.select_data_by_uid,
            GsUser.get_user_cookie_by_uid,
            GsUser.get_user_stoken_by_uid,
        ):
            assert await method("missing-role", "sr") is None
        assert (
            await GsUser.get_user_attr_by_uid(
                "missing-role", "fixture_missing_column", "sr"
            )
            is None
        )
        seen["game_scoped_role_selection"] = True
        if phase == "reopen":
            await GsUser.update_data_by_uid_without_bot_id(
                "101", "gs", cookie="", stoken=None
            )
            await read("actor", "x", "101", cookie="", session=None)
            assert await GsUser.delete_user_data_by_uid("101", "gs") is True
            assert await GsUser.user_exists("101", "gs") is False
            await read("actor", "x", "102", cookie="fixture-cookie-second", session="fixture-session-second")
            assert await GsUser.cookie_validate("102", "gs") is True
            seen["empty_cookie_null_session_then_next_row"] = True
    if side == "native":
        await base_models.engine.dispose()
    else:
        await runtime.stop()
    return seen


def compare_reads(parser, exercise, *, phases=()):
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.worker()
    parser.paths("output")
    parser.add_argument("--child", choices=("native", "loader"))
    if phases:
        parser.add_argument("--phase", choices=phases)
        parser.add_argument("--loader-python", type=Path)
        parser.add_argument("--native-python", type=Path, default=Path(sys.executable))
    else:
        parser.loader_python()
        parser.set_defaults(native_python=Path(sys.executable), phase=None)
    args = parser.parse_args()
    if phases and bool(args.child) != bool(args.phase):
        parser.error("--child and --phase must be specified together")
    if not args.child and not args.loader_python:
        parser.error("provide the frozen worker's --loader-python interpreter")
    worker = parser.verified_worker(args)
    if args.child:
        # Windows creates a loopback wakeup pair while entering the event loop.
        # Block all network and child processes before loading either subject.
        with asyncio.Runner() as runner:
            sys.addaudithook(offline)
            result = runner.run(exercise(args.child, worker, args.phase))
        args.output.write_text(json.dumps(result, indent=2), "utf8")
        return

    report = {"reference": REFERENCE_COMMIT}
    if phases:
        report["worker"] = args.worker_sha256
    else:
        digest = json.loads((ROOT / "profiles/lock.json").read_bytes())["genshin"]["snapshot_sha256"]
        snapshot = ROOT / ".sayu-local/runtime" / f"GenshinUID-{digest}.zip"
        assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == digest
        with ZipFile(snapshot) as source:
            convert = source.read("GenshinUID/GenshinUID/utils/convert.py")
        report.update(genshin_snapshot=digest, worker_sha256=args.worker_sha256, expected=EXPECTED,
                      convert_sha256=hashlib.sha256(convert).hexdigest())
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        report["reference_files" if phases else "sources"] = copy_reference(args.reference.resolve(), root / "native")
        if not phases:
            (root / "loader").mkdir()
            for side in ("native", "loader"):
                (root / side / "convert.py").write_bytes(convert)
        for side, rows in observe_phases(
            args, root, worker, phases, selector="--child", timeout=90 if phases else 60,
            flags=("--worker-sha256", args.worker_sha256), native_python=args.native_python.resolve(),
        ):
            report[side] = dict(zip(phases, rows, strict=True)) if phases else rows[0]
    for phase in phases:
        native, loader = report["native"][phase], report["loader"][phase]
        differences = {k for k in native.keys() | loader.keys() if native.get(k) != loader.get(k)}
        if differences != {"other_adapter_implicit_adapter"}:
            raise ValueError(f"unexpected stored-user differences in {phase}: {differences}")
    args.output.write_text(json.dumps(report, indent=2), "utf8")
    if not phases:
        assert report["native"] == report["loader"] == EXPECTED, "binding read snapshot differs"


def run_case(parser):
    compare_reads(parser, observe)


def run_stored_user(parser):
    compare_reads(parser, observe_user, phases=("write", "reopen"))
