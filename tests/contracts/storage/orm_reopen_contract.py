"""Verify persisted ORM state and stale grants across two runtime generations."""

import ast
import asyncio
import sys
from datetime import date, timedelta
from functools import partial, wraps
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from contracts.support.reference import database_declarations
from contracts.support.runtime_fixture import installed_runtime, select_side, started_plugin
from contracts.support.worker_cases import denied, local_case, raises

PLUGIN = "OwnerProbe"


SOURCE = Path(__file__).resolve().parents[3] / "tests/orm_fixture" / PLUGIN / "__init__.py"


PATH = "gsuid_core.utils.database."


async def oracle():
    """Run only upstream model declarations and methods. Supply isolated sessions."""
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import registry
    from sqlmodel import SQLModel

    class LocalModel(SQLModel, registry=registry()):
        pass

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    active = None

    def session(func):
        @wraps(func)
        async def call(cls, *args, **kwargs):
            nonlocal active
            if active is not None:
                return await func(cls, active, *args, **kwargs)
            async with AsyncSession(engine, expire_on_commit=False) as db, db.begin():
                active = db
                try:
                    return await func(cls, db, *args, **kwargs)
                finally:
                    active = None

        return call

    base = ModuleType(PATH + "base_models")
    models = ModuleType(PATH + "models")
    plugin = ModuleType("oracle")
    ns = vars(base)
    ns.update(
        with_session=session,
        with_read_session=session,
        DatabaseBind=SimpleNamespace,
        core_db=SimpleNamespace(db_type="sqlite"),
        logger=SimpleNamespace(trace=lambda *a: None),
        i18n_t=lambda *a, **kw: "",
        _UPSERT_CHUNK=400,
    )
    nodes = database_declarations("base_models")
    with patch.dict(
        sys.modules, {base.__name__: base, models.__name__: models, plugin.__name__: plugin}
    ):
        imports = [
            node
            for node in nodes
            if isinstance(node, ast.ImportFrom)
            and node.module.split(".")[0] in {"typing", "sqlmodel", "sqlalchemy"}
        ]
        exec(compile(ast.Module(imports, []), "base_models.py", "exec"), ns)
        ns["SQLModel"] = LocalModel
        body = [
            node
            for node in nodes
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Call)
                and getattr(node.value.func, "id", "") == "TypeVar"
            )
            or getattr(node, "name", "")
            in {"_mapped_column", "BaseIDModel", "BaseBotIDModel", "BaseModel", "Bind", "User"}
        ]
        exec(compile(ast.Module(body, []), "base_models.py", "exec"), ns)
        nodes = database_declarations("models")
        imports = [
            node
            for node in nodes
            if isinstance(node, ast.ImportFrom)
            and node.module.split(".")[0] in {"sqlmodel", "sqlalchemy", "base_models"}
        ]
        exec(compile(ast.Module(imports, []), "models.py", "exec"), vars(models))
        exec(compile(SOURCE.read_bytes(), str(SOURCE), "exec"), vars(plugin))
        try:
            async with engine.begin() as conn:
                await conn.run_sync(LocalModel.metadata.create_all)
            return await plugin.exercise()
        finally:
            await engine.dispose()


async def custom_models(start):
    from plugin_bindings import binding_scope

    async with start() as runtime:
        plugin = sys.modules[next(iter(runtime.modules))]
        from gsuid_core.utils.database import base_models as base

        async def identify(cls, session):
            return isinstance(session, base.AsyncSession)

        calls = [
            decorator(func=identify)
            for decorator in (
                base.with_session,
                base.with_read_session,
                base.with_session_budget(1.0),
            )
        ]
        expected = await oracle()
        assert expected[2] == [("a", 7), ("b", 5)] and expected[4] == ["202", "101"]
        row = plugin.Bookmark
        with binding_scope("owner", "adapter", True, writable=True):
            for call in calls:
                assert await call(row)
            assert await plugin.exercise() == expected
            await denied(row.update_data_by_data({"topic": "a"}, {"user_id": "other"}))
            await denied(row.update_data_by_xx({"bot_id": "other"}, score=8))
            await denied(
                row.batch_insert_data_with_update(
                    [row(user_id="other", bot_id="adapter", topic="c", score=9)],
                    ["score"],
                    ["bot_id", "user_id", "topic"],
                )
            )
            assert await row.scores() == expected[2]
        with binding_scope("owner", "adapter", True):
            assert await row.scores() == expected[2]
            await denied(plugin.Profile.get_all_user())
            await denied(row.award("owner", "adapter"))
        with binding_scope("owner", "adapter", True, uid_write=True):
            assert await plugin.Roster.switch_uid_by_game("owner", "adapter") == 0
            assert await plugin.Roster.get_uid_by_game("owner", "adapter") == "101"
        for user, adapter in (("owner", "second"), ("second", "adapter")):
            with binding_scope(user, adapter, True, account_records=True):
                assert await row.scores() == []
                assert await plugin.Profile.get_all_user() == []
                assert await plugin.Roster.get_uid_by_game(user, adapter) is None
                await denied(row.select_data("owner", "adapter"))
    # Even inherited CRUD operations and captured decorators must expire.
    async with start() as runtime:
        current = sys.modules[next(iter(runtime.modules))]
        assert current is not plugin and current.Bookmark is not row
        with binding_scope("owner", "adapter", True, writable=True):
            assert await current.Bookmark.scores() == expected[2]
            assert await current.Roster.get_uid_by_game("owner", "adapter") == "101"
            for call in calls:
                await denied(call(None))
            await denied(row.scores())
            await denied(row.select_rows())
        print("Matched custom models and verified owner, adapter, credential and generation isolation")


async def registrations(bind, resources):
    from port_errors import Unsupported

    original = bind.iter_live_sqlite_paths()
    extra = resources / "probe" / "extra.sqlite"
    with raises(ValueError):
        bind.register_live_sqlite_path(" ", extra)
    for invalid in (
        resources.parent / "outside.db",
        resources / ".." / "outside.db",
        resources,
        resources / "probe.restore-pending",
    ):
        with raises(Unsupported):
            bind.register_live_sqlite_path("invalid", invalid)
    bind.register_live_sqlite_path("  extra ", extra)
    bind.register_live_sqlite_path("duplicate", extra)
    assert bind.iter_live_sqlite_paths() == (*original, extra)
    bind.unregister_live_sqlite_path("extra")
    assert bind.is_registered_live_sqlite(extra)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = extra.with_name(extra.name + suffix)
        assert bind.is_registered_live_sqlite_sidecar(sidecar)
        with raises(Unsupported):
            bind.register_plugin_database("collision", sqlite_path=sidecar)
    with raises(ValueError):
        bind.register_plugin_database("collision", sqlite_path=extra)

    async def untrusted():
        with raises(Unsupported):
            bind.unregister_live_sqlite_path("duplicate")
        with raises(Unsupported):
            bind.register_live_sqlite_path("second", resources / "another.db")

    await asyncio.create_task(untrusted())
    bind.unregister_live_sqlite_path(" duplicate ")
    bind.unregister_live_sqlite_path("missing")
    assert bind.iter_live_sqlite_paths() == original
    assert not extra.exists()
    bind.register_live_sqlite_path("probe", extra)
    return extra


async def retention(stats):
    from plugin_bindings import binding_scope
    from port_errors import Unsupported

    today = date.today()
    edge = today - timedelta(days=1000)
    expired = edge - timedelta(days=1)
    for model, fields in (
        (stats.CoreDataSummary, {}),
        (stats.CoreDataAnalysis, {"target_id": "probe", "command_name": "count"}),
    ):
        with binding_scope("actor", "adapter", True, writable=True):
            dates = [expired] * 402 + [edge, today]
            await model.batch_insert_data(
                [
                    model(date=day, bot_id="test", bot_self_id=str(i), **fields)
                    for i, day in enumerate(dates)
                ]
            )
            remove = stats._delete_outdate_id_batch
            with patch.object(stats, "_delete_outdate_id_batch", wraps=remove) as calls:
                for invalid in (0, -1, True, 10**9):
                    await model.delete_outdate(invalid)
                assert not calls.await_count
                await model.delete_outdate()
                assert [len(call.args[1]) for call in calls.await_args_list] == [400, 2]
            assert sorted(row.date for row in await model.select_rows()) == [edge, today]
        with binding_scope("other", "adapter", True, writable=True):
            assert not await model.select_rows()
            await model.delete_outdate(1)
        with binding_scope("actor", "adapter", True, writable=True):
            assert len(await model.select_rows()) == 2
            await model.delete_outdate(1)
            assert [row.date for row in await model.select_rows()] == [today]
        with raises(Unsupported):
            await model.delete_outdate()


async def retained_data(start, data):
    from port_errors import Unsupported
    from service_settings import management_scope

    async with start() as runtime:
        from gsuid_core.utils.database import bind
        from gsuid_core.utils.database import global_val_models as stats
        from gsuid_core.utils.plugins_config.dashboard_config import MAX_DATA_RETENTION_DAYS
        from gsuid_core.utils.plugins_config.gs_config import CONFIGS_PATH, dashboard_config

        key = "DataRetentionDays"
        assert dashboard_config.get_config(key).data == 1000
        assert MAX_DATA_RETENTION_DAYS == 36500 and dashboard_config.plugin_name is None
        with raises(Unsupported):
            dashboard_config.set_config(key, 90)
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
                extra = await registrations(bind, data / "resources")
                assert dashboard_config.set_config(key, 0)
                assert (CONFIGS_PATH / "dashboard_config.json").is_file()
        with raises(Unsupported):
            bind.unregister_live_sqlite_path("probe")
        await retention(stats)

    async with start() as runtime:
        from gsuid_core.utils.database import bind as current
        from gsuid_core.utils.database import global_val_models as models
        from gsuid_core.utils.plugins_config.gs_config import dashboard_config as reopened
        from plugin_bindings import binding_scope

        assert reopened.get_config(key).data == 0
        assert not current.is_registered_live_sqlite(extra)
        with management_scope(writable=True):
            async with runtime.orm.startup():
                with raises(Unsupported):
                    bind.register_live_sqlite_path("stale", extra)
        with binding_scope("actor", "adapter", True, writable=True):
            with raises(Unsupported):
                await stats.CoreDataAnalysis.delete_outdate()
            await models.CoreDataAnalysis.delete_outdate()

    print("Verified dashboard persistence, scoped live paths, retention batches and isolation")


async def reopen(worker, work, *, package):
    select_side("loader", worker)
    data = work / "data"
    if package == PLUGIN:
        source = work / "plugins"
        path = source / package / "__init__.py"
        path.parent.mkdir(parents=True)
        path.write_bytes(SOURCE.read_bytes())
        start = partial(started_plugin, source, package, data, "probe", runtime_mode="package")
        await custom_models(start)
    else:
        start = partial(
            installed_runtime, work, package, data, "probe", source_root=work, runtime_mode="package"
        )
        await retained_data(start, data)


def run_orm_plugin(parser):
    local_case(parser, partial(reopen, package=PLUGIN))


def run_orm_retention(parser):
    local_case(parser, partial(reopen, package="RetentionProbe"))
