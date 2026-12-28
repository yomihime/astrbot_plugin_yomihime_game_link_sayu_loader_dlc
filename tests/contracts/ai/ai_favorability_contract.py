"""Compare private relationship maintenance, including pre-unique-index rows."""

import asyncio
from contextlib import closing, nullcontext
from pathlib import Path
import sqlite3
import sys

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.storage.orm_retention_contract import raises  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


def probes(script="tests/contracts/ai/ai_favorability_contract.py"):
    return (("ai_core.database.models.UserFavorability", script, (
        "decay_idle_toward_neutral delete_by_persona restore_rows dedupe_user_bot_rows reset_dm_unanswered"
    )),)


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


async def observe(model):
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
    assert await model.dedupe_user_bot_rows() == 2
    assert await model.dedupe_user_bot_rows() == 0
    assert await model.decay_idle_toward_neutral(0, 10) == 0
    assert await model.decay_idle_toward_neutral(3, 10) == 4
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
    assert await model.delete_by_persona("one") == 1
    assert await model.delete_by_persona("one") == 0
    assert await model.restore_rows(backup) == 1
    restored, = await model.list_by_persona("one")
    assert restored.model_dump(exclude={"id"}) == backup[0].model_dump(exclude={"id"})
    return report


async def boundaries(model):
    from plugin_bindings import binding_scope
    from port_errors import Unsupported

    with raises(Unsupported):
        await model.delete_by_persona("one")
    with binding_scope("101", "test", True):
        with raises(Unsupported):
            await model.decay_idle_toward_neutral(1, 100)
    for user, bot in (("102", "test"), ("101", "other")):
        with binding_scope("101", "test", True, preferences=True):
            with raises(Unsupported):
                await asyncio.create_task(model.delete_by_persona("one"))
            with raises(Unsupported):
                await model.reset_dm_unanswered(user, bot, "two")
            with raises(Unsupported):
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


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    native = side == "native"
    sys.path.insert(0, str(root if native else worker))
    if native:
        from gsuid_core.utils.database import base_models as db

        assert db._db_type == "sqlite" and Path(db.db_url).resolve().is_relative_to(root)
        await db.init_database()
        path = Path(db.db_url)
    else:
        import game_profile
        from plugin_bindings import binding_scope
        from plugin_runtime import PluginRuntime
        from sayu_compat import install
        from service_settings import management_scope

        assert game_profile.OFFLINE
        data = root / "data"
        install(game_profile.PACKAGE, "", data, source_root=root, runtime_mode="package")
        runtime = PluginRuntime(data)
        runtime.install(root, game_profile.PACKAGE)
    try:
        from gsuid_core.ai_core.database.models import UserFavorability

        if not native:
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
            path = runtime.orm.partition_path("ai-relationship", ("test", "101"))
        legacy_table(path, UserFavorability)
        with nullcontext() if native else binding_scope("101", "test", True, preferences=True):
            result = await observe(UserFavorability)
        if not native:
            await boundaries(UserFavorability)
        return result
    finally:
        if native:
            await db.engine.dispose()
        else:
            await runtime.stop()


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
