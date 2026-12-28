"""Private user bindings, active UID selection and relationship row ownership."""

import asyncio
import sqlite3
import sys
from contextlib import closing, nullcontext
from pathlib import Path

from contracts.ai.fixtures import create_tables, installed, migrate, native_database, select_side
from contracts.support.worker_cases import denied, refused


def probes(script="tests/contracts/ai/ai_binding_contract.py::ai_favorability"):
    return (("ai_core.database.models.UserFavorability", script, (
        "decay_idle_toward_neutral delete_by_persona restore_rows dedupe_user_bot_rows reset_dm_unanswered"
    )),)


PLUGIN = "OwnerProbe"
SOURCE = Path(__file__).resolve().parents[3] / "tests/orm_fixture" / PLUGIN / "__init__.py"


async def observe_binding(roster, loader):
    from gsuid_core.ai_core.autonomy.observer import (
        collect_bound_uids,
        iter_bind_tables,
    )
    from gsuid_core.utils.database.models import GsBind

    def scope(actor="reader", adapter="local", **flags):
        if loader:
            from plugin_bindings import binding_scope

            return binding_scope(actor, adapter, True, **flags)
        return nullcontext()

    assert {roster, GsBind} <= set(iter_bind_tables())
    key = ("reader", "local")
    with scope(uid_write=True):
        assert await collect_bound_uids(*key) == {}
        for table, game, uid in (
            (GsBind, None, "0101"),
            (GsBind, "sr", "0102"),
            (roster, None, "0201"),
            (roster, None, "0202"),
            (roster, "side", "0203"),
        ):
            assert await table.insert_uid(*key, uid, game_name=game) == 0
        initial = await collect_bound_uids(*key)
        assert await roster.switch_uid_by_game(*key, uid="0202") == 0
    with scope():
        selected = await collect_bound_uids(*key)
        subset = await collect_bound_uids(*key, classes=[roster])
        assert selected == {"GsBind": "0101", "GsBind.sr": "0102", "Roster": "0202", "Roster.side": "0203"}
        assert subset == {k: v for k, v in selected.items() if k.startswith("Roster")}
        if loader:
            await denied(
                collect_bound_uids("another", "local"),
                collect_bound_uids("reader", "another"),
                asyncio.create_task(collect_bound_uids(*key)),
            )
    if loader:
        with scope(uid_read=False), refused():
            await collect_bound_uids(*key)
        with scope(adapter="another"):
            assert await collect_bound_uids("reader") == {}
    with scope(actor="another"):
        assert await collect_bound_uids("another", "local") == {}
    return dict(initial=initial, selected=selected, subset=subset)


def legacy_table(path, model):
    """Only the temporary fixture lacks the post-migration uniqueness constraint."""
    from sqlalchemy import MetaData, UniqueConstraint
    from sqlalchemy.dialects import sqlite
    from sqlalchemy.schema import CreateTable

    assert path.resolve().is_relative_to(Path.cwd())
    table = model.__table__.to_metadata(MetaData())
    unique, = (c for c in table.constraints if isinstance(c, UniqueConstraint))
    table.constraints.remove(unique)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(str(CreateTable(table).compile(dialect=sqlite.dialect())))


async def observe_favorability(model):
    rows = [
        model(id=90, user_id="101", bot_id="test", persona_name=name, favorability=score,
              last_positive_interact_at=ts, dm_unanswered_streak=2)
        for name, score, ts in (
            ("one", 4, 9), ("one", -7, 9), ("two", 1, 9), ("two", -1, 9),
            ("three", 10, 10), ("four", 0, 9), ("five", -2, 9), ("six", 8, 8),
        )
    ]
    assert await model.restore_rows(rows) == 8
    assert await model.restore_rows([]) == 0
    for expected in (2, 0):
        assert await model.dedupe_user_bot_rows() == expected
    for delta, expected in ((0, 0), (3, 4)):
        assert await model.decay_idle_toward_neutral(delta, 10) == expected
    assert await model.reset_dm_unanswered("101", "test", "one") is None
    report = {}
    for name in ("one", "two", "three", "four", "five", "six"):
        row, = await model.list_by_persona(name)
        assert row.id != 90
        report[name] = [row.favorability, row.last_delta, row.last_reason, row.dm_unanswered_streak]
    assert report["one"] == [-4, 3, "decay.idle", 0]
    assert report["two"] == [0, -3, "decay.idle", 2]
    assert report["three"] == [10, 0, "", 2]
    backup = await model.list_by_persona("one")
    for expected in (1, 0):
        assert await model.delete_by_persona("one") == expected
    assert await model.restore_rows(backup) == 1
    restored, = await model.list_by_persona("one")
    assert restored.model_dump(exclude={"id"}) == backup[0].model_dump(exclude={"id"})
    return report


async def boundaries_favorability(model):
    from plugin_bindings import binding_scope

    await denied(lambda: model.delete_by_persona("one"))
    with binding_scope("101", "test", True):
        await denied(lambda: model.decay_idle_toward_neutral(1, 100))
    with binding_scope("101", "test", True, preferences=True), refused():
        await asyncio.create_task(model.delete_by_persona("one"))
    for user, bot in (("102", "test"), ("101", "other")):
        with binding_scope("101", "test", True, preferences=True):
            with refused():
                await model.reset_dm_unanswered(user, bot, "two")
            with refused():
                await model.restore_rows([
                    model(user_id="101", bot_id="test", persona_name="new"),
                    model(user_id=user, bot_id=bot, persona_name="new"),
                ])
            assert not await model.list_by_persona("new")
        with binding_scope(user, bot, True, preferences=True):
            assert await model.delete_by_persona("one") == 0
            assert await model.decay_idle_toward_neutral(1, 100) == 0
            # These fresh owner partitions use the current unique constraint.
            other = model(user_id=user, bot_id=bot, persona_name="one", favorability=5)
            assert await model.restore_rows([other]) == 1
            assert await model.delete_by_persona("one") == 1
    with binding_scope("101", "test", True):
        row, = await model.list_by_persona("one")
        assert row.favorability == -4


async def exercise_binding(side, worker):
    native = select_side(side, worker)
    root = Path.cwd()
    source = root / "gsuid_core/plugins"
    folder = source / PLUGIN
    folder.mkdir(parents=True)
    (folder / "__init__.py").write_bytes(SOURCE.read_bytes())
    if native:
        from gsuid_core.gss import gss
        from gsuid_core.utils.database.models import GsBind

        async with native_database() as db:
            (entry,) = gss.load_plugin(folder)
            roster = gss.cached_import(*entry).Roster
            await create_tables(db.engine, GsBind, roster)
            return await observe_binding(roster, False)

    import sayu_compat
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from service_settings import management_scope

    async def start():
        data = root / "data"
        sayu_compat.install(PLUGIN, "owner", data, source_root=source, runtime_mode="package")
        runtime = PluginRuntime(data)
        with management_scope(writable=True):
            await runtime.start(source, PLUGIN)
        return runtime, sys.modules[next(iter(runtime.modules))].Roster

    runtime, roster = await start()
    try:
        from gsuid_core.ai_core.autonomy import observer
        from gsuid_core.utils.database.models import GsBind

        result = await observe_binding(roster, True)
    finally:
        await runtime.stop()

    async def rejected():
        with binding_scope("reader", "local", True, uid_write=True):
            await denied(
                GsBind.select_data_list("reader"),
                GsBind.delete_uid("reader", "local", "0101"),
                observer.collect_bound_uids("reader", "local"),
            )

    await rejected()
    runtime, current = await start()
    try:
        from gsuid_core.ai_core.autonomy.observer import (
            collect_bound_uids,
            iter_bind_tables,
        )

        await rejected()
        assert current in iter_bind_tables() and {roster, GsBind}.isdisjoint(iter_bind_tables())
        with binding_scope("reader", "local", True):
            assert await collect_bound_uids("reader", "local") == result["selected"]
            await denied(lambda: collect_bound_uids("reader", "local", classes=[roster]))
        return result
    finally:
        await runtime.stop()


async def exercise_favorability(side, worker):
    native = select_side(side, worker)
    if native:
        context = native_database()
    else:
        import game_profile
        from plugin_bindings import binding_scope

        assert game_profile.OFFLINE
        context = installed(game_profile.PACKAGE, source=Path.cwd(), package=True)
    async with context as backend:
        from gsuid_core.ai_core.database.models import UserFavorability

        if native:
            path = Path(backend.db_url)
        else:
            await migrate(backend)
            path = backend.orm.partition_path("ai-relationship", ("test", "101"))
        legacy_table(path, UserFavorability)
        with nullcontext() if native else binding_scope("101", "test", True, preferences=True):
            result = await observe_favorability(UserFavorability)
        if not native:
            await boundaries_favorability(UserFavorability)
        return result
