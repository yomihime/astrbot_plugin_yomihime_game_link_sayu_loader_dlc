"""Compare native SQLite group counts, write batches and transaction boundaries."""

import asyncio
from contextlib import contextmanager
from pathlib import Path
import sys
from unittest.mock import patch

from sqlalchemy import event
from sqlalchemy.engine import Engine

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.storage.orm_retention_contract import raises  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


class InterruptedBatch(Exception):
    pass


@contextmanager
def writes(*, interrupt=False):
    """Observe real UPDATE sizes and committed connections across pooled engines."""
    batches = []
    commits = []
    pending = set()

    def executed(conn, cursor, sql, params, context, many):
        statement = sql.lstrip().upper()
        if statement.startswith(("UPDATE COREGROUP ", "INSERT INTO COREGROUP ")):
            pending.add(conn)
        if statement.startswith("UPDATE COREGROUP "):
            batches.append(len(params))
            if interrupt and len(batches) == 2:
                raise InterruptedBatch

    def committed(conn):
        if conn in pending:
            pending.remove(conn)
            commits.append(True)

    event.listen(Engine, "after_cursor_execute", executed)
    event.listen(Engine, "commit", committed)
    try:
        yield batches, commits
    finally:
        event.remove(Engine, "after_cursor_execute", executed)
        event.remove(Engine, "commit", committed)


async def counts():
    from gsuid_core.utils.database.models import CoreGroup

    return {r.group_name: r.group_count for r in await CoreGroup.get_all_group()}


async def observe():
    from gsuid_core.utils.database import base_models, models
    from gsuid_core.utils.database.models import CoreGroup, CoreUser

    def group(name, gid, count=99, bot="a"):
        return CoreGroup(group_name=name, group_id=gid, group_count=count, bot_id=bot)

    assert models._GROUP_COUNT_UPDATE_CHUNK == 250 and base_models._UPSERT_CHUNK == 400
    async with base_models.core_db.write_session() as session:
        session.add_all([
            group("main", "shared"), group("mirror", "shared", 5, "b"), group("empty", "unused"),
            group("same", "steady", 1), group("placeholder", "1"), group("blank", ""),
        ])
        for i, gid in enumerate(("shared", "shared", "steady", "1", "", None)):
            session.add(CoreUser(user_id=f"user-{i}", group_id=gid, bot_id="b" if i == 1 else "a"))

    expected = dict(main=2, mirror=2, empty=0, same=1, placeholder=99, blank=99)
    with patch.object(models, "_GROUP_COUNT_UPDATE_CHUNK", 2):
        with writes() as (sizes, commits):
            await CoreGroup.update_group_counts()
        assert sizes == [6, 3] and len(commits) == 2, (sizes, commits)
        assert await counts() == expected
        with writes() as (unchanged, commits):
            await CoreGroup.update_group_counts()
        assert not unchanged and not commits

    rows = [group(f"group-{i}", f"id-{i}") for i in range(251)]
    await CoreGroup.batch_insert_data(rows)
    with writes(interrupt=True) as (failed, commits), raises(InterruptedBatch):
        await CoreGroup.update_group_counts()
    assert failed == [750, 3] and len(commits) == 1
    partial = await counts()
    assert sum(partial[row.group_name] == 0 for row in rows) == 250
    with writes() as (retry, commits):
        await CoreGroup.update_group_counts()
    assert retry == [3] and len(commits) == 1
    assert await counts() == expected | {r.group_name: 0 for r in rows}

    def extra(count):
        return [group(f"extra-{i}", f"extra-id-{i}", count) for i in range(3)]

    with patch.object(base_models, "_UPSERT_CHUNK", 2):
        with writes() as (_, inserted):
            await CoreGroup.batch_insert_data(extra(7))
        with writes() as (_, updated):
            await CoreGroup.batch_insert_data_with_update(extra(8), ["group_count"], ["group_id", "group_name"])
        assert len(inserted) == len(updated) == 2
    current = await counts()
    assert all(current[row.group_name] == 8 for row in extra(8))
    return dict(counts=expected, batches=sizes, interrupted=failed, retry=retry, total=len(current))


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(root))
        from gsuid_core.utils.database import base_models

        await base_models.init_database()
        try:
            from gsuid_core.utils.database.startup import create_core_tables

            await create_core_tables()
            return await observe()
        finally:
            await base_models.engine.dispose()

    sys.path.insert(0, str(worker))
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import install
    from service_settings import management_scope

    data = root / "profile"
    install("GroupProbe", "", data, source_root=root)
    runtime = PluginRuntime(data)
    runtime.install(root, "GroupProbe")
    try:
        from gsuid_core.utils.database.models import CoreGroup

        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
                result = await observe()
                with raises(Unsupported):
                    await asyncio.create_task(CoreGroup.update_group_counts())
        for private in (False, True):
            with binding_scope("reader", "local", private, writable=private):
                with raises(Unsupported):
                    await CoreGroup.update_group_counts()
                with raises(Unsupported):
                    await CoreGroup._apply_group_count_chunk([(1, 3)])
        return result
    finally:
        await runtime.stop()


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
