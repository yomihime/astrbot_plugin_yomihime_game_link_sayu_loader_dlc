"""Shared native/Loader database plugin. Uses only the public gsuid_core namespace."""

import asyncio
from pathlib import Path

from gsuid_core import __version__
from gsuid_core.data_store import data_cache_path
from gsuid_core.server import on_core_start
from gsuid_core.utils.api.utils import _HEADER, cache_data


def declare():
    from gsuid_core.data_store import gs_data_path
    from gsuid_core.utils.backup import hints
    from gsuid_core.utils import database as db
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

    assert Roles.__db_bind__ is first and OtherRoles.__db_bind__ is second
    assert "roles" not in db.core_db.metadata.tables
    assert Roles.__table__ is not OtherRoles.__table__
    try:
        first.make_base_model(Entry)
    except TypeError:
        pass
    else:
        raise AssertionError("concrete table accepted as a base")
    first.exec_list.extend(["CREATE INDEX IF NOT EXISTS value_idx ON entry(value)"] * 2)
    assert first.has_pending_tables() and first.has_pending_migrations() and first.needs_setup()
    return first, second, Roles, OtherRoles, Session, Entry, invalid


async def reload_registry():
    from gsuid_core.data_store import gs_data_path
    from gsuid_core.utils.backup.hints import hint_for
    from gsuid_core.utils.database import (
        register_plugin_database, unregister_plugin_database, get_database_bind, startup,
    )

    assert not startup.has_pending_plugin_databases()
    temporary = register_plugin_database("temporary", sqlite_path=gs_data_path / "fixture" / "temp.db")
    assert startup.has_pending_plugin_databases(__name__)
    await startup.prepare_registered_plugin_databases("unrelated")
    assert not temporary.initialized
    await startup.prepare_registered_plugin_databases(__name__)
    assert temporary.initialized and not startup.has_pending_plugin_databases()
    temporary.exec_list.append("CREATE TABLE IF NOT EXISTS late(id INTEGER PRIMARY KEY)")
    assert startup.has_pending_plugin_databases(__name__)
    await startup.prepare_registered_plugin_databases(__name__)
    assert not temporary.needs_setup()
    async with temporary.engine.connect() as conn:
        assert (await conn.exec_driver_sql("PRAGMA table_info(late)")).one()[1] == "id"
    await temporary.dispose()
    assert temporary.needs_setup() and temporary.engine is None
    assert unregister_plugin_database("temporary") is temporary
    assert unregister_plugin_database("temporary") is None and get_database_bind("temporary") is None
    assert hint_for("fixture/temp.db") is None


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


async def exercise(models, reopen):
    from sqlalchemy import text
    from gsuid_core.utils.database import iter_live_sqlite_paths
    from gsuid_core.utils.database.base_models import is_live_sqlite_sidecar

    first, second, Roles, OtherRoles, Session, Entry, invalid = models
    assert all(b.initialized and not b.needs_setup() for b in (first, second))
    assert len(first.exec_list) == 1 and len(iter_live_sqlite_paths()) == 3
    assert is_live_sqlite_sidecar(Path(str(first.db_path) + "-wal"))
    assert first.owned_write_session() is None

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
    roles = await Roles.get_uid_list_by_game("owner", "fixture")
    other = await OtherRoles.get_uid_list_by_game("owner", "fixture")
    stored = await Session.select_data_by_uid("222")
    assert stored and stored.cookie == "fixture-only" and stored.user_id == "owner"
    assert roles == ["222", "111"] and other == ["333"]
    assert await values(None) == ["updated", "explicit", "maker"]
    return dict(roles=roles, independent=other, session_read=True, values=await values(None),
                registration_errors=invalid, index=True, reopened=reopen, late_migration=True)


MODELS = declare()
STARTED = []
CACHE_CALLS = []


@cache_data
async def public_sample(name):
    CACHE_CALLS.append(name)
    return {"name": name, "items": [7]}


@on_core_start()
async def probe_start():
    assert __version__ == "0.12.5" and _HEADER == {"User-Agent": "gsuid-utils/0.12.5"}
    await reload_registry()
    marker = data_cache_path / "public_sample" / "sample.json"
    previous = marker.exists()
    for _ in range(2):
        assert await public_sample("sample") == {"name": "sample", "items": [7]}
    assert marker.is_file() and CACHE_CALLS == ([] if previous else ["sample"])
    STARTED.append(dict(counts=await directory(previous), cached=previous, version=__version__))
