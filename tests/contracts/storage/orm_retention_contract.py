"""Exercise private SQLite registrations and dashboard cleanup on the packaged worker."""

import argparse
import asyncio
from contextlib import chdir, contextmanager
from datetime import date, timedelta
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402


@contextmanager
def raises(kind):
    try:
        yield
    except kind:
        return
    raise AssertionError(f"expected {kind.__name__}")


async def registrations(bind, resources):
    from port_errors import Unsupported

    original = bind.iter_live_sqlite_paths()
    extra = resources / "probe" / "extra.sqlite"
    with raises(ValueError):
        bind.register_live_sqlite_path(" ", extra)
    for invalid in (resources.parent / "outside.db", resources / ".." / "outside.db",
                    resources, resources / "probe.restore-pending"):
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
    for model, fields in ((stats.CoreDataSummary, {}),
                          (stats.CoreDataAnalysis, {"target_id": "probe", "command_name": "count"})):
        with binding_scope("actor", "adapter", True, writable=True):
            dates = [expired] * 402 + [edge, today]
            await model.batch_insert_data([
                model(date=day, bot_id="test", bot_self_id=str(i), **fields)
                for i, day in enumerate(dates)
            ])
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


async def run(worker, work):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from service_settings import management_scope

    data = work / "data"
    name = "RetentionProbe"

    def install():
        sayu_compat.install(name, "probe", data, source_root=work, runtime_mode="package")
        runtime = PluginRuntime(data)
        runtime.install(work, name)
        return runtime

    runtime = install()
    try:
        from gsuid_core.utils.database import bind, global_val_models as stats
        from gsuid_core.utils.plugins_config.gs_config import CONFIGS_PATH, dashboard_config
        from gsuid_core.utils.plugins_config.dashboard_config import MAX_DATA_RETENTION_DAYS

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
    finally:
        await runtime.stop()
    runtime = install()
    try:
        from gsuid_core.utils.database import bind as current, global_val_models as models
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
    finally:
        await runtime.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", required=True, type=Path)
    parser.add_argument("--work", required=True, type=Path)
    args = parser.parse_args()
    worker = args.worker.resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.work.resolve()) as folder, chdir(folder):
        asyncio.run(run(worker, Path(folder)))
    print("Verified dashboard persistence, scoped live paths, retention batches and isolation")
