"""Check the two pinned credential-cache maintenance methods in isolated SQLite stores.

Pass a verified frozen worker and its matching interpreter. Native uses a single
GsCore database; Loader allocates one database per actor and adapter. Each side
is restarted in a separate process. No account service or host is contacted.
"""

import argparse
import asyncio
from contextlib import closing, nullcontext
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.mys.fixture_role_ids import OTHER_ROLE, PRIMARY_ROLE, RAIL_ROLE
from contracts.support.native_contract import REFERENCE_COMMIT, copy_reference, offline


OWNERS = (("first", "one"), ("second", "one"), ("first", "two"))
CASES = ((PRIMARY_ROLE, None), (OTHER_ROLE, "invalid"), (RAIL_ROLE, "limit30"))


def label(owner):
    return "/".join(owner)


def cookie(owner, index):
    return "fixture/cache/" + label(owner) + "/" + str(index)


def digest(fields):
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def snapshot(root):
    states = {label(owner): {"users": [], "cache": []} for owner in OWNERS}
    tokens = {cookie(owner, n): label(owner) for owner in OWNERS for n in range(len(CASES))}
    for path in sorted(root.rglob("*")):
        if path.suffix not in {".db", ".sqlite3"}:
            continue
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            if not db.execute("SELECT 1 FROM sqlite_master WHERE lower(name)='gscache'").fetchone():
                continue
            for row in db.execute("SELECT * FROM gsuser ORDER BY id"):
                data = dict(row)
                status = data.pop("status")
                states[tokens[data["cookie"]]]["users"].append([status, digest(data)])
            for row in db.execute("SELECT * FROM gscache ORDER BY id"):
                states[tokens[row["cookie"]]]["cache"].append(digest(dict(row)))
    return states


async def exercise(side, phase, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(root))
        from gsuid_core.utils.database import base_models
        await base_models.init_database()
        from gsuid_core.utils.database import startup
        await startup.create_core_tables()
        def scope(owner, private=True, account=True):
            return nullcontext()
    else:
        sys.path.insert(0, str(worker))
        from plugin_bindings import binding_scope
        from plugin_runtime import PluginRuntime
        from port_errors import Unsupported
        from sayu_compat import install
        from service_settings import management_scope
        source, data = root / "plugins", root / "private"
        source.mkdir(exist_ok=True)
        install("Fixture", "gs", data, source_root=source)
        runtime = PluginRuntime(data)
        runtime.install(source, "Fixture")
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
        def scope(owner, private=True, account=True):
            return binding_scope(*owner, private, account_records=account)

    from gsuid_core.utils.database.models import GsCache, GsUser
    before = snapshot(root)
    events = {}
    if phase == 1:
        assert all(row == {"users": [], "cache": []} for row in before.values())
        with scope(OWNERS[0]):
            assert await GsCache.delete_all_cache(GsUser) is True
            assert await GsCache.delete_error_cache(GsUser) is True
        for owner in OWNERS:
            with scope(owner):
                for n, (uid, status) in enumerate(CASES):
                    token = cookie(owner, n)
                    assert await GsUser.full_insert_data(user_id=owner[0], bot_id=owner[1],
                                                         cookie=token, uid=uid, status=status) == 0
                    assert await GsCache.insert_cache_data(token, uid=uid)
                    if n == 2:
                        assert await GsCache.insert_cache_data(token, uid=uid)
        seeded = snapshot(root)
        assert all((len(s["users"]), len(s["cache"])) == (3, 4) for s in seeded.values())
        with scope(OWNERS[0]):
            assert await GsCache.delete_error_cache(GsUser) is True
        assert snapshot(root) == seeded
        events["empty_success_and_error_cleanup_retained_all"] = True

    elif phase == 2:
        assert all((len(s["users"]), len(s["cache"])) == (3, 4) for s in before.values())
        from sqlalchemy import event
        from sqlalchemy.engine import Engine

        executed_updates = []
        def fail_after_update(connection, cursor, sql, parameters, context, many):
            if context.isupdate and context.compiled.statement.table.name.lower() == "gsuser":
                executed_updates.append(cursor.rowcount)
                raise OSError("synthetic failure after real status UPDATE")

        event.listen(Engine, "after_cursor_execute", fail_after_update)
        try:
            with scope(OWNERS[0]):
                try:
                    await GsCache.delete_all_cache(GsUser)
                except OSError as error:
                    assert error.args == ("synthetic failure after real status UPDATE",)
                else:
                    raise AssertionError("cache transaction suppressed the failure")
        finally:
            event.remove(Engine, "after_cursor_execute", fail_after_update)
        assert len(executed_updates) == 1 and snapshot(root) == before
        events["failure_after_executed_update_rolled_back"] = True
        if side == "loader":
            from gsuid_core.utils.database.base_models import Cache, User

            async def denied(operation):
                try:
                    await operation
                except Unsupported:
                    return
                raise AssertionError("expected scoped cache maintenance denial")
            for fn in (GsCache.delete_error_cache, GsCache.delete_all_cache):
                for private, account in ((True, False), (False, True)):
                    with scope(OWNERS[0], private, account):
                        await denied(fn(GsUser))
                with scope(OWNERS[0]):
                    await denied(fn(GsCache))
                    await denied(fn(User))
                    await denied(getattr(Cache, fn.__name__)(GsUser))
                    await denied(asyncio.create_task(fn(GsUser)))
            assert snapshot(root) == before
            events["forbidden_calls"] = 12
        with scope(OWNERS[0]):
            assert await GsCache.delete_all_cache(GsUser) is True
            cleared = snapshot(root)
            assert await GsCache.delete_all_cache(GsUser) is True
            assert snapshot(root) == cleared
        for owner in OWNERS:
            key = label(owner)
            if side == "loader" and owner != OWNERS[0]:
                assert cleared[key] == before[key]
            else:
                assert not cleared[key]["cache"]
                assert cleared[key]["users"] == [
                    [None if st == "limit30" else st, h] for st, h in before[key]["users"]
                ]
        events["cleared_owners"] = 1 if side == "loader" else 3

    elif phase == 3 and side == "loader":
        # A misplaced legacy row must prevent a whole-file operation even
        # when the caller otherwise has the correct private account grant.
        owner = OWNERS[1]
        owner_key = hashlib.sha256(json.dumps([owner[1], owner[0]]).encode()).hexdigest()
        db_path = runtime.orm.root / (owner_key + ".sqlite3")
        token = cookie(owner, 1)
        with closing(sqlite3.connect(db_path)) as db, db:
            assert db.execute("UPDATE gsuser SET user_id=? WHERE cookie=?",
                              ("misplaced", token)).rowcount == 1
        misplaced = snapshot(root)
        for fn in (GsCache.delete_error_cache, GsCache.delete_all_cache):
            with scope(owner):
                try:
                    await fn(GsUser)
                except Unsupported:
                    pass
                else:
                    raise AssertionError("misplaced owner rows must reject cache maintenance")
            assert snapshot(root) == misplaced
        with closing(sqlite3.connect(db_path)) as db, db:
            assert db.execute("UPDATE gsuser SET user_id=? WHERE cookie=?",
                              (owner[0], token)).rowcount == 1
        events["misplaced_user_rows_prevent_writes"] = True

    if side == "native":
        await base_models.engine.dispose()
    return {"before": before, "after": snapshot(root), "events": events, "pid": os.getpid()}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--reference", type=Path, default=Path(__file__).resolve().parents[3] / ".sayu-local/reference")
    p.add_argument("--worker", type=Path, required=True)
    p.add_argument("--worker-sha256", required=True)
    p.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    p.add_argument("--child", choices=("native", "loader"))
    p.add_argument("--phase", type=int)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    worker = args.worker.resolve()
    assert hashlib.sha256(worker.read_bytes()).hexdigest() == args.worker_sha256
    if args.child:
        result = asyncio.run(exercise(args.child, args.phase, worker))
    else:
        result = {"worker": args.worker_sha256, "native_commit": REFERENCE_COMMIT}
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            result["reference"] = copy_reference(args.reference.resolve(), tmp / "native")
            (tmp / "loader").mkdir()
            for side in ("native", "loader"):
                phases = []
                for phase in (1, 2, 3):
                    out = tmp / f"{side}-{phase}.json"
                    exe = args.loader_python.resolve() if side == "loader" else sys.executable
                    subprocess.run([str(exe), "-IB", "-X", "utf8", str(Path(__file__).resolve()),
                                    "--child", side, "--phase", str(phase), "--output", str(out),
                                    "--worker", str(worker), "--worker-sha256", args.worker_sha256],
                                   cwd=tmp / side, check=True, timeout=120)
                    phases.append(json.loads(out.read_bytes()))
                assert len({ph["pid"] for ph in phases}) == 3
                assert phases[0]["after"] == phases[1]["before"]
                assert phases[1]["after"] == phases[2]["before"] == phases[2]["after"]
                result[side] = phases
    args.output.write_text(json.dumps(result, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
