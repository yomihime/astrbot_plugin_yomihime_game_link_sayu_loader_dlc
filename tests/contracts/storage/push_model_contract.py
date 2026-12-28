"""Compare push settings in native and archived Loader SQLite sessions."""

import argparse
import asyncio
from contextlib import nullcontext
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from zipfile import ZipFile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from build_local import ROOT, worker_archive  # noqa: E402
from contracts.support.reference import COMMIT as REFERENCE_COMMIT, REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402

PLUGIN = "StarRailUID"
MODEL = "StarRailUID/StarRailUID/utils/database/model.py"
UID = "100000081"
FIXTURE = ROOT / "tests/push_fixture/PushFixture/__init__.py"


async def builtin_settings(mode, phase, scope):
    import pickle
    from gsuid_core.utils.database import _legacy_mihoyo_models, base_models, models
    from gsuid_core.utils.database.base_models import Push
    from gsuid_core.utils.database.config_switch import set_database_value

    table = models.GsPush
    assert table.__bases__ == (Push,)
    paths = {}
    names = ["GsBind", "GsCache", "GsPush", "GsUID", "GsUser"]
    assert _legacy_mihoyo_models.__all__ == names
    for name in names:
        cls = getattr(models, name)
        assert cls is getattr(_legacy_mihoyo_models, name)
        assert cls.__module__ == _legacy_mihoyo_models.__name__
        assert pickle.loads(pickle.dumps(cls)) is cls
        paths[name] = cls.__module__
    for module, exported in (
        (models, ("Subscribe", "CoreUser", "CoreGroup", "CoreTag")),
        (base_models, ("BaseIDModel", "BaseBotIDModel", "BaseModel", "Bind", "User", "Cache", "Push")),
    ):
        for name in exported:
            cls = getattr(module, name)
            assert cls.__module__ == module.__name__
            assert pickle.loads(pickle.dumps(cls)) is cls
            paths[name] = cls.__module__

    async def read():
        row = await table.select_data_by_uid("settings-role")
        return row.model_dump() if row else None

    async def change(field):
        return await set_database_value(table, "gs", "gs开启", field, "settings-role", "adapter", "on")

    result = {"classes": paths}
    with scope(write=True):
        if phase == "seed":
            assert await read() is None
            assert await change("不存在") is None
            assert await read() is None
            result["reply"] = await change("体力")
            assert result["reply"] == "✅体力推送\n📝已设置为on"
        row = await read()
        assert row["resin_push"] == "on" and row["uid"] == "settings-role"
        assert row["resin_value"] == 140 and row["coin_value"] == 2100
        result["persisted"] = row
        if phase == "reopen":
            result["reply"] = await change("宝钱")
            result["update"] = await table.update_data_by_uid("settings-role", "adapter", resin_value=173)
            result["changed"] = await read()
            assert result["changed"]["coin_push"] == "on" and result["changed"]["resin_value"] == 173
            result["delete"] = await table.delete_row(uid="settings-role")
            assert await read() is None
    if mode == "loader" and phase == "seed":
        from port_errors import Unsupported

        with scope(write=True):
            for attempt in (
                table.update_data_by_data({"uid": "settings-role"}, {"bot_id": "foreign"}),
                table.full_insert_data(bot_id="foreign", uid="foreign-role"),
                asyncio.create_task(table.delete_row(uid="settings-role")),
            ):
                try:
                    await attempt
                except Unsupported:
                    pass
                else:
                    raise AssertionError("push mutation escaped the owner or task")
            assert await read() == row
            assert await table.select_data_by_uid("foreign-role") is None
        for actor, adapter in (("other", "adapter"), ("current", "other")):
            with scope(actor, adapter, write=True):
                assert await read() is None
                assert await table.update_data_by_uid("settings-role", adapter, resin_value=99) == 0
                assert (await read())["resin_value"] == 99
        with scope():
            try:
                await change("宝钱")
            except Unsupported:
                pass
            else:
                raise AssertionError("read-only delivery changed push settings")
            assert await read() == row
    return result


async def commands(mode, phase, archive):
    sys.addaudithook(offline)
    work = Path.cwd()
    if mode == "native":
        sys.path.insert(0, str(work))
        from gsuid_core.handler import handle_event
        from gsuid_core.models import Message, MessageReceive
        from gsuid_core.server import GsServer
        from gsuid_core.utils.database import base_models as base
        from gsuid_core.utils.database.models import GsBind, GsPush
        from contracts.plugins.plugin_surface_contract import native_frames

        await base.init_database()
        async with base.engine.begin() as conn:
            for model in (GsBind, GsPush):
                await conn.run_sync(model.__table__.create, checkfirst=True)
        server = GsServer()
        entry, = server.load_plugin(work / "gsuid_core/plugins/PushFixture")
        server.cached_import(*entry)

        async def invoke(actor, text):
            event = MessageReceive(bot_id="adapter", bot_self_id="receiver", user_id=actor, user_type="direct",
                                   user_pm=6, msg_id=text, content=[Message("text", text)])
            frames = await native_frames(handle_event, event)
            return [part["data"] for frame in frames for part in frame["content"]]

    else:
        sys.path.insert(0, str(archive))
        namespace = {"__name__": "settings_worker"}
        with ZipFile(archive) as bundle:
            exec(compile(bundle.read("__main__.py"), "worker.pyz/__main__.py", "exec"), namespace)
        worker = namespace["Worker"](work / "plugins", work / "data")
        await worker.start()
        assert len(worker.plugin.modules) == 1 and not any(worker.plugin.modules.values())

        async def invoke(actor, text, *, capability="account"):
            event = dict(actor_id=actor, adapter_id="adapter", bot_self_id="receiver",
                         message_id=text, conversation_kind="direct", group_id="")
            result = await worker.handle(dict(owner_action=True, private_image=True, event=event,
                                              capability_id=capability, text=text))
            return [part["text"] for part in result["parts"]]

    try:
        actions = ("remember", "inspect") if phase == "seed" else ("inspect", "forget", "inspect")
        if mode == "loader" and phase == "reopen":
            from port_errors import Unsupported

            try:
                await invoke("actor", "forget", capability="direct")
            except Unsupported:
                pass
            else:
                raise AssertionError("ordinary command could delete private settings")
        actual = [await invoke("actor", text) for text in actions]
        expected = [["on/140"], ["on/140"]] if phase == "seed" else [["on/140"], ["removed"], ["unbound"]]
        assert actual == expected, actual
        assert await invoke("peer", "inspect") == ["unbound"]
        return actual
    finally:
        if mode == "native":
            await base.engine.dispose()
        else:
            await worker.plugin.stop()


async def check(mode, phase, archive, config_switch=False, builtin_only=False):
    sys.addaudithook(offline)
    work = Path.cwd()
    if mode == "native":
        sys.path.insert(0, str(work))
        from gsuid_core.utils.database import base_models as base

        await base.init_database()

        def scope(*args, **kwargs):
            return nullcontext()

        src = work / "gsuid_core/plugins"
    else:
        sys.path.insert(0, str(archive))
        import sayu_compat as host
        from plugin_bindings import binding_scope
        from plugin_runtime import PluginRuntime
        from service_settings import management_scope
        from port_errors import Unsupported

        src = work / "plugins"
        data = work / "data"
        data.mkdir(exist_ok=True)
        host.install(PLUGIN, "sr", data, source_root=src)
        runtime = PluginRuntime(data)
        runtime.install(src, PLUGIN)

        def scope(actor="current", adapter="adapter", *, write=False):
            return binding_scope(
                actor,
                adapter,
                True,
                subscription_event=("receiver", "message") if write else None,
                uid_write=True,
                preferences=True,
                account_records=True,
            )

    if builtin_only:
        if mode == "native":
            from gsuid_core.utils.database.models import GsPush

            async with base.engine.begin() as connection:
                await connection.run_sync(GsPush.__table__.create, checkfirst=True)
        else:
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
        try:
            return await builtin_settings(mode, phase, scope)
        finally:
            if mode == "native":
                await base.engine.dispose()
            else:
                await runtime.stop()

    from gsuid_core.utils.database.base_models import Push, BaseBotIDModel
    from gsuid_core.webconsole import site
    from gsuid_core.webconsole.mount_app import site as admin_site

    assert site is admin_site and Push.__bases__ == (BaseBotIDModel,)
    name = "plugins." + MODEL[:-3].replace("/", ".")
    spec = importlib.util.spec_from_file_location(name, src / MODEL)
    model = importlib.util.module_from_spec(spec)
    sys.modules[name] = model
    spec.loader.exec_module(model)
    table = model.SrPush
    assert model.SrPushAdmin.model is table
    assert model.SrPushAdmin in site.plugins_page[PLUGIN]
    if config_switch:
        from sqlmodel import Field
        from gsuid_core.utils.database.config_switch import set_database_value

        class AlternateOptions(Push, table=True):
            __module__ = name
            sample_uid: str
            status_flag: str = Field(default="off", schema_extra={"json_schema_extra": {"hint": "set-mode"}})

            @classmethod
            async def update_data_by_uid(cls, uid, bot_id=None, game_name=None, **data):
                if data.get("status_flag") not in ("on", "off"):
                    return -1
                return await super().update_data_by_uid(uid, bot_id, game_name, **data)

        async def change(model, uid, game, prefix, suffix, value="on"):
            return await set_database_value(model, game, prefix, suffix, uid, "adapter", value)

    if mode == "loader":
        assert not site.is_start
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
                if phase == "seed":
                    await table.full_insert_data(bot_id="startup", sr_uid="startup-uid")
                assert await table.select_data_by_uid("startup-uid", "sr")
    else:
        from sqlmodel import SQLModel

        async with base.engine.begin() as conn:
            await conn.run_sync(
                lambda sync: SQLModel.metadata.create_all(
                    sync, tables=[table.__table__] + ([AlternateOptions.__table__] if config_switch else [])
                )
            )

    result = {"columns": list(table.__table__.columns.keys())}
    if phase == "seed":
        with scope(write=True):
            assert await table.select_data_by_uid(UID, "sr") is None
            for threshold in (180, 225):
                assert (
                    await table.full_insert_data(
                        bot_id="adapter", sr_uid=UID, stamina_value=threshold
                    )
                    == 0
                )
    with scope():
        row = await table.select_data_by_uid(UID, "sr")
        assert row.stamina_value == 180 and row.stamina_push == "off"
        result["first"] = row.model_dump()
        result["list"] = [x.stamina_value for x in await table.select_rows(sr_uid=UID)]
        assert result["list"] == [180, 225]
        try:
            await table.select_data_by_uid(UID, "gs")
        except ValueError as exc:
            result["missing_field"] = str(exc)
        else:
            raise AssertionError("undefined game column accepted")
    if config_switch:
        with scope(write=True):
            if phase == "seed":
                await AlternateOptions.full_insert_data(bot_id="adapter", sample_uid=UID)
                other = await change(AlternateOptions, UID, "sample", "set-", "mode")
                assert other == "✅status_flag\n📝已设置为on"
                actual = await change(table, UID, "sr", "sr开启", "派遣")
                assert actual == "✅派遣推送\n📝已设置为on"
                assert await change(table, UID, "sr", "sr开启", "未知") is None
                rejected = await change(AlternateOptions, UID, "sample", "set-", "mode", "invalid")
                assert rejected == "❌status_flag\n📝设置失败"
                result["switch_messages"] = [actual, other, rejected]
            result["stored_switches"] = [
                (await table.select_data_by_uid(UID, "sr")).go_push,
                (await AlternateOptions.select_data_by_uid(UID, "sample")).status_flag,
            ]
            assert result["stored_switches"] == ["on", "on"]
        if mode == "loader":
            with scope():
                try:
                    await change(table, UID, "sr", "sr开启", "派遣", "off")
                except Unsupported:
                    pass
                else:
                    raise AssertionError("a read-only delivery changed a switch")
            with scope("peer", "adapter"):
                assert await AlternateOptions.select_data_by_uid(UID, "sample") is None
    if mode == "loader":
        for actor, adapter in (("peer", "adapter"), ("current", "second-adapter")):
            with scope(actor, adapter):
                assert await table.select_data_by_uid(UID, "sr") is None
                assert not await table.select_rows()

        async def denied(coro):
            try:
                await coro
            except Unsupported:
                return
            raise AssertionError("push mutation or read escaped its grant")

        with scope():
            assert await table.select_data_by_uid("startup-uid", "sr") is None
            await denied(
                table.update_data_by_uid(UID, "adapter", "sr", stamina_push="on")
            )
            await denied(table.full_insert_data(bot_id="adapter", sr_uid="100000082"))
            await denied(table.delete_row(sr_uid=UID))
            await denied(table.select_rows(bot_id="second-adapter"))
            await denied(asyncio.create_task(table.select_data_by_uid(UID, "sr")))
        with binding_scope("current", "adapter", False):
            await denied(table.select_rows())
        await denied(table.select_rows())
    if phase == "reopen":
        with scope(write=True):
            result["update"] = await table.update_data_by_uid(
                UID, "adapter", "sr", stamina_value=150
            )
            result["updated"] = (
                await table.select_data_by_uid(UID, "sr")
            ).stamina_value
            result["removed"] = await table.delete_row(sr_uid=UID)
            assert (
                result["updated"] == 150
                and await table.select_data_by_uid(UID, "sr") is None
            )
    if mode == "loader":
        await runtime.stop()
    else:
        await base.engine.dispose()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--builtin-only", action="store_true", help="compare built-in GsPush and account model identities")
    modes.add_argument("--config-switch", action="store_true", help="also exercise the pinned field-hint helper")
    modes.add_argument("--commands", action="store_true", help="dispatch the same private role settings plugin")
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--worker-sha256")
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument(
        "--reference", type=Path, default=REFERENCE
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--child", choices=("native", "loader"))
    parser.add_argument("--phase", choices=("seed", "reopen"))
    parser.add_argument("--libraries", type=Path)
    args = parser.parse_args()
    if args.worker and hashlib.sha256(args.worker.read_bytes()).hexdigest() != args.worker_sha256:
        parser.error("worker digest mismatch")
    if args.child and args.commands:
        report = asyncio.run(commands(args.child, args.phase, args.worker))
    elif args.child:
        if args.child == "native" and not args.builtin_only:
            # This plugin imports fastapi-amis-admin, which needs the plugin's
            # pinned FastAPI version on both sides of the offline comparison.
            sys.path.insert(0, str(args.libraries))
        report = asyncio.run(check(args.child, args.phase, args.worker, args.config_switch, args.builtin_only))
    else:
        lock = json.loads((ROOT / "profiles/lock.json").read_bytes())["starrail"]
        report = {"reference": REFERENCE_COMMIT}
        if args.commands:
            lock = dict(package="PushFixture", prefix="fixture", module_id="sayusr")
            source = FIXTURE.read_bytes()
            report["fixture_sha256"] = hashlib.sha256(source).hexdigest()
        elif not args.builtin_only:
            snapshot = ROOT / ".sayu-local/runtime" / f"{PLUGIN}-{lock['snapshot_sha256']}.zip"
            assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == lock["snapshot_sha256"]
            with ZipFile(snapshot) as z:
                source = z.read(MODEL)
            report.update(snapshot=lock["snapshot_sha256"], model_sha256=hashlib.sha256(source).hexdigest())
        with tempfile.TemporaryDirectory() as dir_name:
            root = Path(dir_name)
            libraries = subprocess.check_output(
                [
                    str(args.loader_python.resolve()),
                    "-IB",
                    "-c",
                    "import sysconfig; print(sysconfig.get_path('purelib'))",
                ],
                text=True,
            ).strip()
            archive = args.worker.resolve() if args.worker else root / "worker.pyz"
            if not args.worker:
                archive.write_bytes(worker_archive(lock, offline=True))
            report["worker_sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
            for mode, exe in (
                ("native", sys.executable),
                ("loader", args.loader_python.resolve()),
            ):
                work = root / mode
                work.mkdir()
                if mode == "native":
                    copy_reference(args.reference.resolve(), work)
                if not args.builtin_only:
                    filename = "PushFixture/__init__.py" if args.commands else MODEL
                    target = work / ("gsuid_core/plugins" if mode == "native" else "plugins") / filename
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(source)
                report[mode] = []
                for phase in ("seed", "reopen"):
                    out = work / "observation.json"
                    subprocess.run(
                        [
                            str(exe),
                            "-IB",
                            "-X",
                            "utf8",
                            __file__,
                            "--child",
                            mode,
                            *(["--config-switch"] if args.config_switch else []),
                            *(["--builtin-only"] if args.builtin_only else []),
                            *(["--commands"] if args.commands else []),
                            "--libraries",
                            libraries,
                            "--phase",
                            phase,
                            "--output",
                            str(out),
                            "--worker",
                            str(archive),
                            "--worker-sha256",
                            report["worker_sha256"],
                        ],
                        cwd=work,
                        timeout=60,
                        check=True,
                    )
                    report[mode].append(json.loads(out.read_bytes()))
        assert report["native"] == report["loader"]
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf8")


if __name__ == "__main__":
    main()
