"""Shared native/Loader database plugin. Uses only the public gsuid_core namespace."""

import asyncio
from pathlib import Path

from gsuid_core import __version__
from gsuid_core.data_store import data_cache_path
from gsuid_core.server import on_core_shutdown, on_core_start, on_core_start_before
from gsuid_core.utils.api.utils import _HEADER, cache_data


def declare():
    from gsuid_core.data_store import gs_data_path
    from gsuid_core.utils.backup import hints
    from gsuid_core.utils import database as db
    from gsuid_core.utils.database import startup
    from gsuid_core.utils.database.base_models import BaseIDModel, Bind, User, is_live_sqlite_sidecar

    options = dict(sqlite_path=gs_data_path / "fixture" / "profile.sqlite")
    first = db.register_plugin_database("profile", **options, read_concurrency=2)
    assert first is db.register_plugin_database("profile", dsn=first.dsn)
    assert first.belongs_to_plugin(__name__)
    assert first.make_base_model() is first.make_base_model(BaseIDModel)
    assert db.core_db is BaseIDModel.__db_bind__ is db.get_database_bind("core")
    assert hints.hint_for("fixture/profile.sqlite").kind == "user_data"
    second = db.register_plugin_database("other", sqlite_path=gs_data_path / "fixture" / "other.db",
                                         register_backup=False)
    assert hints.hint_for("fixture/other.db") is None
    assert first.metadata is not second.metadata and first.write_gate is not second.write_gate
    assert db.iter_database_binds(include_core=False) == (first, second)
    assert not is_live_sqlite_sidecar(Path(str(first.db_path) + "-wal"))
    invalid = []
    for name, kwargs in (("core", options), ("x", options), ("reused", options),
                         ("profile", dict(sqlite_path=gs_data_path / "elsewhere")),
                         ("memory", dict(dsn="sqlite+aiosqlite:///:memory:"))):
        try:
            db.register_plugin_database(name, **kwargs)
        except ValueError as exc:
            invalid.append(type(exc).__name__)
    assert invalid == ["ValueError"] * 5

    class Roles(first.make_base_model(Bind), table=True):
        __tablename__ = "roles"
        uid: str | None = None

    class OtherRoles(second.make_base_model(Bind), table=True):
        __tablename__ = "roles"
        uid: str | None = None

    class Session(first.make_base_model(User), table=True):
        __tablename__ = "credential"
        uid: str | None = None

    class Entry(first.make_base_model(), table=True):
        __tablename__ = "entry"
        value: str

    register_tables(first, second, Entry)
    assert Roles.__db_bind__ is first and OtherRoles.__db_bind__ is second
    # Role discovery and session dispatch must see the same inherited bind.
    Roles.__db_bind__ = None
    assert "roles" not in db.core_db.metadata.tables
    assert Roles.__table__ is not OtherRoles.__table__
    try:
        first.make_base_model(Entry)
    except TypeError:
        pass
    else:
        raise AssertionError("concrete table accepted as a base")
    first.exec_list.extend(["CREATE INDEX IF NOT EXISTS value_idx ON entry(value)"] * 2)
    startup.exec_list.extend([
        "CREATE TABLE IF NOT EXISTS boot_probe(id INTEGER PRIMARY KEY)",
        "INSERT INTO boot_probe VALUES (1)",
        "INVALID MIGRATION",
        "INSERT INTO boot_probe VALUES (2)",
    ])
    assert first.has_pending_tables() and first.has_pending_migrations() and first.needs_setup()
    return first, second, Roles, OtherRoles, Session, Entry, invalid


def register_tables(first, second, entry):
    from typing import ClassVar

    from sqlmodel import Field, SQLModel
    from gsuid_core.utils.database.base_models import BaseIDModel, _resolve_bind, core_db
    from gsuid_core.webconsole.mount_app import GsAdminModel, PageSchema, site

    def item(base):
        class InventoryItem(base, table=True):
            value: str

        return InventoryItem

    class Left(first.make_base_model(), table=True):
        __tablename__ = "item_note"
        value: str

    class PrivateModel(SQLModel):
        metadata = second.metadata
        __db_bind__: ClassVar = second

    class Right(PrivateModel, table=True):
        __tablename__ = "item_note"
        __db_bind__ = None
        id: int | None = Field(default=None, primary_key=True)
        value: str

    class Declared:
        __db_bind__ = first

    class Shadow:
        def __get__(self, instance, owner):
            raise AssertionError("bind lookup invoked a descriptor")

    class Derived(Declared):
        __db_bind__ = Shadow()

    assert _resolve_bind(self_or_cls=Derived) is first and _resolve_bind(Derived()) is core_db
    assert _resolve_bind(Right) is _resolve_bind(Right(value="sample")) is second

    class LeftPage(GsAdminModel):
        model = Left
        page_schema = PageSchema(label="Notes", icon="sample")

    class RightPage(GsAdminModel):
        model = Right

    class PrivatePage(GsAdminModel):
        model = item(second.make_base_model())

    class CorePage(GsAdminModel):
        model = item(BaseIDModel)

    class EntryPage(GsAdminModel):
        model = entry

    site.register_admin(LeftPage, PrivatePage, LeftPage, EntryPage, RightPage, CorePage)


async def managed_tables(reopen):
    from sqlalchemy import text
    from gsuid_core.utils.database import admin_api as api, csv_import as csv
    from gsuid_core.utils.database.base_models import with_read_session

    @with_read_session
    async def read_note(model, session):
        return await session.scalar(text("SELECT value FROM item_note WHERE id=1"))

    plugin = api.get_plugin_databases("DatabaseFixture")
    tables = [(t.table_name, t.table_title) for t in plugin.tables]
    assert tables == [
        ("profile:item_note", "Notes"), ("other:inventoryitem", "other:inventoryitem"),
        ("entry", "entry"), ("other:item_note", "other:item_note"), ("inventoryitem", "inventoryitem"),
    ], tables
    assert api.get_table_info("item_note") is None
    assert await api.create_record("item_note", {"value": "wrong"}) is None
    rows = {}
    for key in ("profile:item_note", "other:item_note", "inventoryitem", "other:inventoryitem"):
        if not reopen:
            assert (await api.create_record(key, {"value": "new"}))["id"] == 1
            assert (await api.update_record(key, 1, {"value": "saved"}))["value"] == "saved"
            raw = f"id,value\n1,{key}\n2,tmp\n".encode()
            result = await csv.import_table_csv(key, raw, "merge", key)
            assert (result.inserted, result.updated) == (1, 1)
            if key.endswith(":item_note"):
                filtered = await api.get_table_data(key, search="tmp", search_columns="value")
                assert filtered.items == [{"id": 2, "value": "tmp"}]
                result = await csv.import_table_csv(key, raw, "replace", key)
                assert (result.inserted, result.deleted) == (2, 2)
            assert await api.delete_record(key, 2)
        rows[key] = (await api.get_table_data(key)).items
        assert rows[key] == [{"id": 1, "value": key}]
        if key.endswith(":item_note"):
            model = api.get_table_info(key).model_class
            assert await read_note(model(value="sample")) == key
        data = b"".join([part async for part in api.iter_table_csv(key)])
        assert data == api.CSV_BOM + f"id,value\n1,{key}\n".encode()
    return dict(tables=tables, rows=rows)


@on_core_start_before(priority=-96)
async def before_init():
    from gsuid_core.utils.database import base_models

    await base_models.init_database()
    assert not MODELS[0].initialized
    PHASES.append("registered")


@on_core_start_before(priority=-91)
async def before_tables():
    assert MODELS[0].initialized and MODELS[0].has_pending_tables()
    PHASES.append("initialized")


@on_core_start_before(priority=-81)
async def before_sql():
    assert not MODELS[0].has_pending_tables() and MODELS[0].has_pending_migrations()
    PHASES.append("tables")


@on_core_start_before(priority=-79)
async def after_sql():
    from gsuid_core.utils.database import base_models

    assert not MODELS[0].needs_setup()
    async with base_models.engine.connect() as conn:
        ids = (await conn.exec_driver_sql("SELECT id FROM boot_probe ORDER BY id")).scalars().all()
        assert ids == [1, 2]
    PHASES.append("migrated")


async def reload_registry():
    from gsuid_core.data_store import gs_data_path
    from gsuid_core.utils.backup.hints import hint_for
    from gsuid_core.utils.database import (
        register_plugin_database, unregister_plugin_database, get_database_bind, startup,
    )
    from gsuid_core.utils.database.bind import run_migration_statements

    assert not startup.has_pending_plugin_databases()
    temporary = register_plugin_database("temporary", sqlite_path=gs_data_path / "fixture" / "temp.db")
    assert startup.has_pending_plugin_databases(__name__)
    await startup.prepare_registered_plugin_databases("unrelated")
    assert not temporary.initialized
    await startup.prepare_registered_plugin_databases(__name__)
    assert temporary.initialized and not startup.has_pending_plugin_databases()
    temporary.exec_list.extend([
        "CREATE TABLE IF NOT EXISTS late(id INTEGER PRIMARY KEY)",
        "DELETE FROM late",
        "INSERT INTO late VALUES (10)",
        "INVALID MIGRATION",
        "INSERT INTO late VALUES (10), (11)",
        "INSERT INTO late VALUES (12)",
        "DELETE FROM late",
    ])
    assert startup.has_pending_plugin_databases(__name__)
    await startup.prepare_registered_plugin_databases(__name__)
    assert not temporary.needs_setup()
    assert len(temporary.exec_list) == 6
    await run_migration_statements(temporary.async_maker, [
        "INSERT INTO late VALUES (12)", "INSERT INTO late VALUES (13)",
    ])
    await startup.ensure_core_database_tables()
    await startup.trans_adapter()
    async with temporary.engine.connect() as conn:
        assert (await conn.exec_driver_sql("PRAGMA table_info(late)")).one()[1] == "id"
        ids = (await conn.exec_driver_sql("SELECT id FROM late ORDER BY id")).scalars().all()
        assert ids == [10, 12, 13]
    await temporary.dispose()
    assert temporary.needs_setup() and temporary.engine is None
    assert unregister_plugin_database("temporary") is temporary
    assert unregister_plugin_database("temporary") is None and get_database_bind("temporary") is None
    assert hint_for("fixture/temp.db") is None
    return ids


def backup_paths(reopen):
    from gsuid_core.data_store import gs_data_path
    from gsuid_core.utils.backup import hints
    from gsuid_core.utils.backup.backup_core import backup_dir_covers_path, resolve_backup_src
    from gsuid_core.utils.path_safety import PathEscapeError
    from gsuid_core.utils.plugins_config.gs_config import backup_config

    old = "fixture/old"
    new = "fixture/new"
    hints.register_backup_path("sample", new, "config", "settings", replaces=[old])
    hints.register_backup_path("sample", "fixture/cache", "regenerable", "cache", True)
    hints.register_backup_path("sample", "fixture/data", "user_data", "data", replaces=["removed"])
    assert {h.rel for h in hints.hints_under("fixture")} == {
        new, "fixture/cache", "fixture/data", "fixture/profile.sqlite",
    }
    foreign = f"Z:/foreign/{gs_data_path.name}/{old}"
    assert resolve_backup_src(foreign) == gs_data_path / old
    assert hints.merge_backup_dir([foreign, "unused"], [new, new], ["unused"]) == [old, new]
    try:
        hints.merge_backup_dir([], ["../outside"], [])
    except PathEscapeError:
        pass
    else:
        raise AssertionError("backup path escaped root")
    if not reopen:
        backup_config.set_config("backup_dir", [old])
        backup_config.set_config("backup_hint_applied", ["removed"])
        backup_config.update_config()
    else:
        assert new in backup_config.get_config("backup_dir").data
    hints.ensure_default_backup_hints()
    paths = list(backup_config.get_config("backup_dir").data)
    applied = list(backup_config.get_config("backup_hint_applied").data)
    assert hints.apply_default_hints(paths, applied) == (paths, applied, False)
    assert new in paths and old not in paths and "fixture/cache" not in paths
    assert "fixture/data" in applied and "fixture/data" not in paths
    assert backup_dir_covers_path(gs_data_path / new)
    assert {"GsData.db", "config.json", "configs", "plugins_configs"} <= set(paths)
    hints.unregister_backup_paths("sample")
    assert hints.hint_for(new) is None
    return paths


async def directory(reopen):
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.utils.database.models import CoreUser, CoreGroup
    from sqlmodel import select

    if not reopen:
        async with async_maker.begin() as session:
            session.add_all([
                CoreGroup(bot_id="fixture", group_id=k, group_count=19)
                for k in ("1", "room", "empty")
            ])
            session.add_all([
                CoreUser(bot_id="fixture", group_id="room", user_id=k)
                for k in ("one", "two")
            ])
    await CoreGroup.update_group_counts()
    await CoreGroup.update_group_counts()
    async with async_maker() as session:
        groups = (await session.execute(select(CoreGroup))).scalars().all()
        counts = {row.group_id: row.group_count for row in groups}
    assert counts == {"1": 19, "empty": 0, "room": 2}
    return counts


async def observe_sessions(bind, entry):
    from sqlalchemy import inspect, select, text

    async def state(session):
        started = session.in_transaction()
        mode = await session.scalar(text("PRAGMA journal_mode"))
        query_only = await session.scalar(text("PRAGMA query_only"))
        return [started, mode, query_only]

    @bind.with_read_session
    async def decorated(cls, session):
        return await state(session)

    async with bind.read_session() as reader:
        initial = await state(reader)
        cursor = await reader.stream(select(entry.value).order_by(entry.id).execution_options(yield_per=1))
        try:
            head = (await cursor.fetchone())[0]
            async with bind.write_session() as writer:
                assert writer is not reader
                await writer.execute(text("UPDATE entry SET value='during' WHERE id=2"))
            rest = [item[0] async for item in cursor]
        finally:
            await cursor.close()
    async with bind.write_session() as writer:
        assert await writer.scalar(text("SELECT value FROM entry WHERE id=2")) == "during"
        await writer.execute(text("UPDATE entry SET value='explicit' WHERE id=2"))
    try:
        async with bind.write_session() as writer:
            row = await writer.get(entry, 1)
            row.value = "discarded"
            await writer.flush()
            raise ArithmeticError
    except ArithmeticError:
        expired = inspect(row).expired
    return dict(explicit=initial, decorated=await decorated(None), stream=[head, *rest], expired=expired)


async def exercise(models, reopen):
    from sqlalchemy import text
    from gsuid_core.utils.database import iter_live_sqlite_paths
    from gsuid_core.utils.database.base_models import (
        get_all_table_ddl, get_simple_schema_info, is_live_sqlite_sidecar,
    )

    first, second, Roles, OtherRoles, Session, Entry, invalid = models
    assert all(b.initialized and not b.needs_setup() for b in (first, second))
    assert len(first.exec_list) == 1 and len(iter_live_sqlite_paths()) == 3
    assert is_live_sqlite_sidecar(Path(str(first.db_path) + "-wal"))
    assert first.owned_write_session() is None
    tables = sorted(await get_all_table_ddl(first.engine))
    assert tables == sorted(await get_simple_schema_info(first.engine))
    assert tables == ["credential", "entry", "item_note", "roles"]

    @first.with_read_session
    async def values(cls, session):
        return list((await session.execute(text("SELECT value FROM entry ORDER BY id"))).scalars())

    @first.with_session_budget(4)
    async def nested(cls, session):
        assert first.owned_write_session() is session
        async with first.read_session() as read:
            assert read is session
        await session.execute(text("INSERT INTO entry(value) VALUES ('outer')"))
        try:
            async with first.write_session() as inner:
                assert inner is session
                await inner.execute(text("INSERT INTO entry(value) VALUES ('nested')"))
                raise LookupError
        except LookupError:
            pass
        assert await values(None) == ["outer"]
        await OtherRoles.insert_uid("owner", "fixture", "333")
        assert first.owned_write_session() is session and second.owned_write_session() is None

    if not reopen:
        assert await values(None) == []
        assert await Roles.insert_uid("owner", "fixture", "111") == 0
        assert await Roles.insert_uid("owner", "fixture", "222") == 0
        assert await Roles.switch_uid_by_game("owner", "fixture") == 0
        await Session.insert_data(user_id="owner", bot_id="fixture", uid="222", cookie="fixture-only")
        await nested(None)
        try:
            async with first.write_session(immediate=True) as session:
                await session.execute(text("INSERT INTO entry(value) VALUES ('rollback')"))
                raise ArithmeticError
        except ArithmeticError:
            pass
        from gsuid_core.utils.database.base_models import DatabaseWriteTimeout

        try:
            async with first.write_session(budget_s=0.1) as session:
                await session.execute(text("INSERT INTO entry(value) VALUES ('timed_out')"))
                await asyncio.sleep(2)
        except DatabaseWriteTimeout:
            pass
        else:
            raise AssertionError("write did not time out")
        async with first.write_session(immediate=True) as session:
            await session.execute(text("INSERT INTO entry(value) VALUES ('explicit')"))
        async with first.async_maker() as session:
            await session.execute(text("INSERT INTO entry(value) VALUES ('uncommitted')"))
        async with first.async_maker.begin() as session:
            session.add(Entry(value="maker"))
        await Entry.batch_insert_data_with_update([Entry(id=1, value="updated")], ["value"], ["id"])
    async with first.read_session() as session:
        indexes = (await session.execute(text("PRAGMA index_list(entry)"))).all()
        assert any(row[1] == "value_idx" for row in indexes)
    sessions = await observe_sessions(first, Entry)
    assert sessions["explicit"] == sessions["decorated"] == [True, "wal", 1]
    assert sessions["stream"] == ["updated", "explicit", "maker"] and sessions["expired"]
    roles = await Roles.get_uid_list_by_game("owner", "fixture")
    other = await OtherRoles.get_uid_list_by_game("owner", "fixture")
    stored = await Session.select_data_by_uid("222")
    assert stored and stored.cookie == "fixture-only" and stored.user_id == "owner"
    assert roles == ["222", "111"] and other == ["333"]
    assert await values(None) == ["updated", "explicit", "maker"]
    return dict(roles=roles, independent=other, session_read=True, values=await values(None),
                registration_errors=invalid, index=True, reopened=reopen, late_migration=True,
                managed=await managed_tables(reopen), schema=tables, sessions=sessions)


MODELS = declare()
PHASES = []
SHUTDOWN = []
STARTED = []
CACHE_CALLS = []


@on_core_shutdown(priority=104)
async def before_close():
    SHUTDOWN.append(MODELS[0].initialized)


@on_core_shutdown(priority=106)
async def after_close():
    SHUTDOWN.append(MODELS[0].initialized)


@cache_data
async def public_sample(name):
    CACHE_CALLS.append(name)
    return {"name": name, "items": [7]}


@on_core_start()
async def probe_start():
    assert __version__ == "0.13.0" and _HEADER == {"User-Agent": "gsuid-utils/0.13.0"}
    assert PHASES == ["registered", "initialized", "tables", "migrated"]
    ids = await reload_registry()
    marker = data_cache_path / "public_sample" / "sample.json"
    previous = marker.exists()
    for _ in range(2):
        assert await public_sample("sample") == {"name": "sample", "items": [7]}
    assert marker.is_file() and CACHE_CALLS == ([] if previous else ["sample"])
    STARTED.append(dict(counts=await directory(previous), cached=previous, version=__version__,
                        phases=PHASES, migrations=ids, paths=backup_paths(previous)))
