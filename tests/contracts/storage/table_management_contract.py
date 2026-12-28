"""Compare a registered SQLModel table on native GsCore and a frozen worker."""

import argparse
import asyncio
from builtins import anext
from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import COMMIT, REFERENCE, copy_reference
from contracts.support.native_contract import offline
from contracts.storage.sqlite_maintenance_cases import check_generations, observe_legacy, observe_maintenance

PLUGIN = Path(__file__).resolve().parents[3] / "tests/player_fixture/table_plugin.py"


async def child(args):
    sys.addaudithook(offline)
    work = Path.cwd()
    source = work / "gsuid_core/plugins"
    target = source / "Inventory"
    target.mkdir(parents=True)
    shutil.copyfile(PLUGIN, target / "__init__.py")
    if args.mode == "native":
        sys.path.insert(0, str(work))
        from gsuid_core.utils.database import base_models as base

        await base.init_database()
        try:
            legacy = await observe_legacy()
            sys.path.insert(0, str(source.parent))
            plugin = import_module("plugins.Inventory")
            async with base.engine.begin() as connection:
                await connection.run_sync(plugin.InventoryItem.__table__.create)
            maintenance = await observe_maintenance()
            return dict(await plugin.observe(), legacy=legacy, maintenance=maintenance)
        finally:
            await base.engine.dispose()

    sys.path.insert(0, str(args.worker))
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import install
    from service_settings import management_scope

    data = work / "profile"
    install("Inventory", "inv", data, source_root=source)
    runtime = PluginRuntime(data)
    runtime.install(source, "Inventory")
    from gsuid_core.utils.database import base_models as base, startup

    previous = base.sqlite_consistent_snapshot, base.apply_pending_db_restore, startup.move_database
    with management_scope(writable=True):
        async with runtime.orm.startup():
            legacy = await observe_legacy(runtime)
            plugin = import_module("plugins.Inventory")
            await runtime.orm.migrate()
            maintenance = await observe_maintenance(runtime)
    api, table = plugin.api, plugin.TABLE
    with binding_scope("owner", "adapter", True, writable=True):
        result = dict(await plugin.observe(), legacy=legacy, maintenance=maintenance)
        stream = api.iter_table_csv(table)
        await anext(stream)
    with binding_scope("other", "adapter", True, writable=True):
        assert (await api.get_table_data(table)).total == 0
        try:
            await anext(stream)
        except Unsupported:
            pass
        else:
            raise AssertionError("table stream crossed an owner boundary")
    with binding_scope("owner", "adapter", True, account_records=True):
        for op in (
            api.get_table_data(table),
            api.delete_record(table, 1),
            plugin.csv.import_table_csv(table, b"id,label\n1,item\n", "replace", table),
        ):
            try:
                await op
            except Unsupported:
                continue
            raise AssertionError("account access granted administrative table access")
    with binding_scope("owner", "adapter", True, writable=True):
        assert (await api.get_table_data(table)).total == 204
    await runtime.stop()
    install("Inventory", "inv", data, source_root=source)
    fresh = PluginRuntime(data)
    fresh.install(source, "Inventory")
    try:
        from gsuid_core.utils.database import admin_api, csv_import

        assert admin_api is not api and csv_import is not plugin.csv
        await check_generations(fresh, previous)
        assert admin_api.get_table_info(table) is None
        try:
            api.get_table_info(table)
        except Unsupported:
            pass
        else:
            raise AssertionError("retired table registry remained accessible")
        with binding_scope("owner", "adapter", True, writable=True):
            for op in (
                api.get_table_data(table),
                api.delete_record(table, 1),
                plugin.csv.import_table_csv(table, b"id,label\n1,item\n", "replace", table),
                anext(api.iter_table_csv(table)),
            ):
                try:
                    await op
                except Unsupported:
                    continue
                raise AssertionError("retired table operation reached the next generation")
    finally:
        await fresh.stop()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("native", "loader"))
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--loader-python", type=Path)
    parser.add_argument("--worker-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    assert sha256(args.worker.read_bytes()).hexdigest() == args.worker_sha256
    if args.mode:
        result = asyncio.run(child(args))
    else:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            files = copy_reference(args.reference.resolve(), root / "native")
            (root / "loader").mkdir()
            runs = {}
            for mode, exe in (
                ("native", sys.executable),
                ("loader", args.loader_python.resolve()),
            ):
                output = root / (mode + ".json")
                subprocess.run(
                    [
                        exe,
                        "-IB",
                        "-X",
                        "utf8",
                        __file__,
                        "--mode",
                        mode,
                        "--worker",
                        args.worker.resolve(),
                        "--worker-sha256",
                        args.worker_sha256,
                        "--output",
                        output,
                    ],
                    cwd=root / mode,
                    check=True,
                    timeout=120,
                )
                runs[mode] = json.loads(output.read_bytes())
            assert runs["native"] == runs["loader"]
            result = dict(
                reference=COMMIT,
                verified=files,
                worker=args.worker_sha256,
                plugin=sha256(PLUGIN.read_bytes()).hexdigest(),
                matched=runs["loader"],
                other_owner_rows=0,
                rejected_management_calls=3,
                expired_stream_denied=True,
                retired_registry_denied=True,
            )
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, default=str), encoding="utf8"
    )


if __name__ == "__main__":
    main()
