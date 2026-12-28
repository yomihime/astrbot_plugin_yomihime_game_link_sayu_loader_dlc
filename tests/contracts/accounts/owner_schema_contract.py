"""Compare the pinned Waves startup hook on a legacy SQLite table and private owner stores.

Run with the native reference interpreter and pass the frozen Waves worker, its
SHA-256 and --loader-python. Use --expect-legacy-gap only for the recorded
pre-reconciliation worker. The default requires repaired existing stores.
"""

import argparse
import asyncio
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from zipfile import ZipFile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import REFERENCE_COMMIT, copy_reference, offline  # noqa: E402
from contracts.storage.orm_contract import PLUGIN, ROOT, load_models  # noqa: E402

BASELINE_WORKER = "060e898ebf0ad2716aa738bbfbbbb720f579c5a65f3740ec1b90161aea0a06b2"
OLD_COLUMNS = ["id", "user_id"]
NEW_COLUMNS = [*OLD_COLUMNS, "lang"]


def seed(path, name):
    path.parent.mkdir(exist_ok=True, parents=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE WavesLangSettings(id INTEGER PRIMARY KEY, user_id VARCHAR UNIQUE)"
        )
        db.execute("INSERT INTO WavesLangSettings(user_id) VALUES (?)", (name,))


def state(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return {
            "columns": [
                row[1] for row in db.execute("PRAGMA table_info(WavesLangSettings)")
            ],
            "owners": [
                row[0]
                for row in db.execute(
                    "SELECT user_id FROM WavesLangSettings ORDER BY id"
                )
            ],
            "new_table": bool(
                db.execute("PRAGMA table_info(WavesUserActivity)").fetchall()
            ),
        }


async def native_case(source):
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    from gsuid_core.utils.database import base_models

    await base_models.init_database()
    from gsuid_core.utils.database import startup

    models = load_models(source)
    database = Path(base_models.DB_PATH)
    seed(database, "old")
    await startup.create_core_tables()
    await startup.trans_adapter()
    before = state(database)
    await models._waves_auto_migrate()
    return {
        "before_hook": before,
        "after": state(database),
        "value": await models.WavesLangSettings.get_lang("old"),
    }


async def loader_case(source, worker):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import install
    from service_settings import management_scope

    data = Path.cwd() / "data"
    install(PLUGIN, "ww", data, source_root=source)
    runtime = PluginRuntime(data)
    runtime.install(source, PLUGIN)
    orm = runtime.orm

    def owner_file(name):
        identity = json.dumps(["adapter", name]).encode()
        return orm.path(sha256(identity).hexdigest() + ".sqlite3")

    async def language(name):
        with binding_scope(name, "adapter", True, preferences=True):
            try:
                return await models.WavesLangSettings.get_lang(name)
            except Unsupported as exc:
                if "owner table differs from its declared model" not in str(exc):
                    raise
                return {"error": "owner_schema_mismatch"}

    schema = orm.path("schema.sqlite3")
    seed(schema, "startup")
    seed(owner_file("old"), "old")
    with management_scope(writable=True):
        async with orm.startup():
            models = load_models(source)
            await orm.migrate()
            before = state(owner_file("old"))
            await models._waves_auto_migrate()
    first = await language("old")
    with binding_scope("new", "adapter", True, writable=True):
        assert orm.access().path == owner_file("new")

    # A previous generation might already have upgraded the template while
    # leaving one owner behind. Repeat once more to check idempotent reopen.
    seed(owner_file("stale"), "stale")
    history = []
    for _ in range(2):
        with management_scope(writable=True):
            async with orm.startup():
                await orm.migrate()
                await models._waves_auto_migrate()
        history.append(
            {name: state(owner_file(name)) for name in ("old", "stale", "new")}
        )
    assert history[0] == history[1]
    return {
        "before_hook": before,
        "template": state(schema),
        "empty": state(orm.path("empty.sqlite3")),
        "first": first,
        "owners": history[-1],
        "values": {name: await language(name) for name in history[-1]},
    }


def verify(native, loader, legacy):
    assert (
        native["before_hook"]
        == loader["before_hook"]
        == {"columns": OLD_COLUMNS, "owners": ["old"], "new_table": True}
    )
    assert native["value"] == ""
    assert native["after"] == {
        "columns": NEW_COLUMNS,
        "owners": ["old"],
        "new_table": True,
    }
    assert loader["template"] == {**native["after"], "owners": ["startup"]}
    assert (
        loader["empty"] == loader["owners"]["new"] == {**native["after"], "owners": []}
    )
    expected = {"error": "owner_schema_mismatch"} if legacy else native["value"]
    assert loader["first"] == expected and loader["values"]["new"] == ""
    for name in ("old", "stale"):
        assert loader["values"][name] == expected
        assert loader["owners"][name] == {
            "columns": OLD_COLUMNS if legacy else NEW_COLUMNS,
            "owners": [name],
            "new_table": True,
        }


def run(args, work):
    worker = args.worker.resolve()
    if sha256(worker.read_bytes()).hexdigest() != args.worker_sha256:
        raise ValueError("worker digest mismatch")
    if args.expect_legacy_gap and args.worker_sha256 != BASELINE_WORKER:
        raise ValueError("legacy comparison requires the recorded baseline worker")
    lock = json.loads((ROOT / "profiles/lock.json").read_bytes())["waves"]
    digest = lock["snapshot_sha256"]
    snapshot = ROOT / f".sayu-local/runtime/{PLUGIN}-{digest}.zip"
    if sha256(snapshot.read_bytes()).hexdigest() != digest:
        raise ValueError("pinned Waves source digest mismatch")
    source = work / "source"
    prefix = f"{PLUGIN}/{PLUGIN}/utils/database/"
    with ZipFile(snapshot) as archive:
        for name in archive.namelist():
            if name.startswith(prefix):
                archive.extract(name, source)
    copied = copy_reference(args.reference.resolve(), work / "native")
    (work / "loader").mkdir()
    results = {}
    for side, exe in (
        ("native", sys.executable),
        ("loader", args.loader_python.resolve()),
    ):
        receipt = work / f"{side}.json"
        subprocess.run(
            [
                exe,
                "-IB",
                "-X",
                "utf8",
                __file__,
                "--side",
                side,
                "--source",
                source,
                "--worker",
                worker,
                "--worker-sha256",
                args.worker_sha256,
                "--output",
                receipt,
            ],
            check=True,
            cwd=work / side,
            timeout=120,
        )
        results[side] = json.loads(receipt.read_bytes())
    verify(results["native"], results["loader"], args.expect_legacy_gap)
    return {
        "reference": REFERENCE_COMMIT,
        "reference_files": copied,
        "snapshot_sha256": digest,
        "worker_sha256": args.worker_sha256,
        "outcome": "confirmed_legacy_gap"
        if args.expect_legacy_gap
        else "matched_native",
        **results,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--worker-sha256", required=True)
    parser.add_argument(
        "--reference", type=Path, default=ROOT / ".sayu-local/reference"
    )
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--expect-legacy-gap", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--side", choices=("native", "loader"), help=argparse.SUPPRESS)
    parser.add_argument("--source", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.side:
        if sha256(args.worker.read_bytes()).hexdigest() != args.worker_sha256:
            raise ValueError("worker digest mismatch")
        case = (
            native_case(args.source)
            if args.side == "native"
            else loader_case(args.source, args.worker)
        )
        result = asyncio.run(case)
    else:
        with tempfile.TemporaryDirectory() as directory:
            result = run(args, Path(directory))
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8"
    )


if __name__ == "__main__":
    main()
