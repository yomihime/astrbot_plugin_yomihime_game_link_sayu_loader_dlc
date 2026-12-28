"""Compare owner binding lookups while a second SQLite connection holds an uncommitted write."""

import argparse
import asyncio
from contextlib import closing, nullcontext
import hashlib
import json
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.support.reference import COMMIT as REFERENCE_COMMIT, REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402

ACTOR, ADAPTER = "reader", "fixture"
SNAPSHOT = json.loads((ROOT / "profiles/lock.json").read_bytes())["genshin"][
    "snapshot_sha256"
]
EXPECTED = [
    ["000000001", "000000003"],
    ["000000001", "000000003"],
    ["000000001", "000000003"],
    ["000000002", "000000004"],
]


async def observe(mode, worker):
    sys.addaudithook(offline)
    work = Path.cwd()
    if mode == "native":
        sys.path.insert(0, str(work))
        from gsuid_core.utils.database import base_models
        from gsuid_core.utils.database.models import GsBind

        await base_models.init_database()
        async with base_models.engine.begin() as conn:
            await conn.run_sync(GsBind.__table__.create, checkfirst=True)
        database, table = base_models.DB_PATH, "gsbind"
    else:
        sys.path.insert(0, str(worker))
        from sayu_compat import install
        from plugin_runtime import PluginRuntime
        from plugin_bindings import binding_scope

        data = work / "data"
        data.mkdir()
        install("bindings_probe", "", data, source_root=work)
        PluginRuntime(data).install(work, "bindings_probe")
        from gsuid_core.utils.database.models import GsBind

        database, table = GsBind.path, "bindings"

    from gsuid_core.utils.database.api import get_uid

    gs_get_uid = runpy.run_path(str(work / "convert.py"))["get_uid"]
    ev = SimpleNamespace(text="", at=None, user_id=ACTOR, bot_id=ADAPTER, group_id=None)

    async def read():
        # The Genshin caller uses its original helper, Star Rail its public core helper.
        values = []
        for getter, args in (
            (gs_get_uid, (None, ev)),
            (get_uid, (None, ev, GsBind, "sr")),
        ):
            try:
                values.append(await getter(*args))
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                    raise
                values.append(exc.sqlite_errorname)
        return values

    def delivery(**kwargs):
        return (
            nullcontext()
            if mode == "native"
            else binding_scope(ACTOR, ADAPTER, True, **kwargs)
        )

    with delivery(writable=True, account_records=True):
        assert (
            await GsBind.full_insert_data(
                user_id=ACTOR,
                bot_id=ADAPTER,
                group_id="group",
                uid="_000000001__000000005_",
                sr_uid="_000000003__000000006_",
            )
            == 0
        )

    observations = []
    with closing(sqlite3.connect(database)) as writer, delivery():
        for finish in (writer.rollback, writer.commit):
            writer.execute("BEGIN IMMEDIATE")
            affected = writer.execute(
                f"UPDATE {table} SET uid=?,sr_uid=? WHERE user_id=? AND bot_id=?",
                ("_000000002__000000005_", "_000000004__000000006_", ACTOR, ADAPTER),
            )
            assert affected.rowcount == 1
            observations.append(await read())
            finish()
            observations.append(await read())
        for game, expected in ((None, ["000000002", "000000005"]), ("sr", ["000000004", "000000006"])):
            assert await GsBind.get_uid_list_by_game(ACTOR, ADAPTER, game) == expected
    return observations


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--reference", type=Path, default=REFERENCE)
    p.add_argument("--worker", type=Path, required=True)
    p.add_argument("--worker-sha256", required=True)
    p.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--child", choices=("native", "loader"))
    args = p.parse_args()
    if args.child:
        args.output.write_text(
            json.dumps(asyncio.run(observe(args.child, args.worker))), "utf8"
        )
        return
    worker = args.worker.resolve()
    digest = hashlib.sha256(worker.read_bytes()).hexdigest()
    assert digest == args.worker_sha256
    snapshot = ROOT / ".sayu-local/runtime" / f"GenshinUID-{SNAPSHOT}.zip"
    assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == SNAPSHOT
    with ZipFile(snapshot) as source:
        convert = source.read("GenshinUID/GenshinUID/utils/convert.py")
    report = {
        "reference": REFERENCE_COMMIT,
        "genshin_snapshot": SNAPSHOT,
        "worker_sha256": digest,
        "convert_sha256": hashlib.sha256(convert).hexdigest(),
        "expected": EXPECTED,
    }
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        report["sources"] = copy_reference(args.reference.resolve(), base / "native")
        (base / "loader").mkdir()
        for mode, exe in (
            ("native", sys.executable),
            ("loader", args.loader_python.resolve()),
        ):
            work = base / mode
            (work / "convert.py").write_bytes(convert)
            output = work / "result.json"
            subprocess.run(
                [
                    str(exe),
                    "-IB",
                    "-X",
                    "utf8",
                    __file__,
                    "--child",
                    mode,
                    "--worker",
                    str(worker),
                    "--worker-sha256",
                    digest,
                    "--output",
                    str(output),
                ],
                cwd=work,
                check=True,
                timeout=60,
            )
            report[mode] = json.loads(output.read_bytes())
    args.output.write_text(json.dumps(report, indent=2), "utf8")
    assert report["native"] == report["loader"] == EXPECTED, (
        "binding read snapshot differs"
    )


if __name__ == "__main__":
    main()
