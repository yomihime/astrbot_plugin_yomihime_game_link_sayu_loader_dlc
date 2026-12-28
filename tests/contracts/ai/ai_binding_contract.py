"""Compare binding discovery, active UID selection and generation ownership."""

import asyncio
from contextlib import nullcontext
from pathlib import Path
import sys
from unittest import TestCase

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402

PLUGIN = "OwnerProbe"
SOURCE = Path(__file__).resolve().parents[3] / "tests/orm_fixture" / PLUGIN / "__init__.py"


async def observe(roster, loader):
    from gsuid_core.ai_core.autonomy.observer import collect_bound_uids, iter_bind_tables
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
            from port_errors import Unsupported

            for call in (
                collect_bound_uids("another", "local"),
                collect_bound_uids("reader", "another"),
                asyncio.create_task(collect_bound_uids(*key)),
            ):
                with TestCase().assertRaises(Unsupported):
                    await call
    if loader:
        with scope(uid_read=False), TestCase().assertRaises(Unsupported):
            await collect_bound_uids(*key)
        with scope(adapter="another"):
            assert await collect_bound_uids("reader") == {}
    with scope(actor="another"):
        assert await collect_bound_uids("another", "local") == {}
    return dict(initial=initial, selected=selected, subset=subset)


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    source = root / "gsuid_core/plugins"
    folder = source / PLUGIN
    folder.mkdir(parents=True)
    (folder / "__init__.py").write_bytes(SOURCE.read_bytes())
    if side == "native":
        sys.path.insert(0, str(root))
        from gsuid_core.gss import gss
        from gsuid_core.utils.database import base_models
        from gsuid_core.utils.database.models import GsBind

        await base_models.init_database()
        try:
            (entry,) = gss.load_plugin(folder)
            roster = gss.cached_import(*entry).Roster
            async with base_models.engine.begin() as conn:
                for model in (GsBind, roster):
                    await conn.run_sync(model.__table__.create, checkfirst=True)
            return await observe(roster, False)
        finally:
            await base_models.engine.dispose()

    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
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

        result = await observe(roster, True)
    finally:
        await runtime.stop()

    async def rejected():
        with binding_scope("reader", "local", True, uid_write=True):
            for action in (
                GsBind.select_data_list("reader"),
                GsBind.delete_uid("reader", "local", "0101"),
                observer.collect_bound_uids("reader", "local"),
            ):
                with TestCase().assertRaises(Unsupported):
                    await action

    await rejected()
    runtime, current = await start()
    try:
        from gsuid_core.ai_core.autonomy.observer import collect_bound_uids, iter_bind_tables

        await rejected()
        assert current in iter_bind_tables() and {roster, GsBind}.isdisjoint(iter_bind_tables())
        with binding_scope("reader", "local", True):
            assert await collect_bound_uids("reader", "local") == result["selected"]
            with TestCase().assertRaises(Unsupported):
                await collect_bound_uids("reader", "local", classes=[roster])
        return result
    finally:
        await runtime.stop()


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
