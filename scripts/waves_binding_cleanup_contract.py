"""Check upstream Waves unbinding and associated stamina-row cleanup across restarts.

Run with the reference interpreter and a sealed DLC --package/--sha256. The
external transport is offline. Import legacy rows between stopped processes
only if the frozen worker cannot create them through the upstream method.
"""

import argparse
import ast
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import upstream_account_contract as contract
from fixture_role_ids import PRIMARY_ROLE, SECOND_BINDING_ROLE
from native_contract import copy_reference
from waves_owner_preference_contract import OWNERS, offline_startup


ROLES = (PRIMARY_ROLE, SECOND_BINDING_ROLE)
PHASE = "SAYU_BINDING_CLEANUP_PHASE"
BASELINE_WORKER = "27705eb115ccfc3c3c09cba25ee2016379122317a1a711df381fc19c0c3d9f2e"


def read(path):
    return json.loads(path.read_bytes())


def databases(work):
    for p in sorted((work / "data").rglob("*")):
        if p.suffix not in (".sqlite3", ".db"):
            continue
        with closing(sqlite3.connect(p.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE lower(name)='wavesbind'").fetchone():
                yield p, db


def snapshot(work):
    binds = []
    rows = []
    fingerprints = {"WavesBind": [], "WavesStaminaRecord": []}
    for _, db in databases(work):
        binds.extend(db.execute("SELECT user_id,bot_id,uid FROM WavesBind WHERE uid IS NOT NULL AND uid != ''"))
        rows.extend(db.execute("SELECT user_id,bot_id,uid,mr_value FROM WavesStaminaRecord"))
        db.row_factory = sqlite3.Row
        for table, values in fingerprints.items():
            for record in db.execute(f'SELECT * FROM "{table}"'):
                fields = dict(record)
                # Include SQL NULL, all represented columns, and the physical
                # primary key. No credential or delivery address is exported.
                raw = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
                values.append([fields["user_id"], fields["bot_id"], sha256(raw).hexdigest()])
    return {
        "binds": sorted(map(list, binds)), "rows": sorted(map(list, rows)),
        "full_row_fingerprints": {table: sorted(values) for table, values in fingerprints.items()},
    }


def business_state(state):
    # Independently generated row IDs can differ between the single native DB
    # and three isolated owner DBs. Compare full rows against each side's own baseline.
    return state["binds"], state["rows"]


def import_native_rows(native, loader):
    # Only the disposable databases created by the unmodified native method.
    # Copy by actual owner/adapter between processes; do not touch bindings.
    sources = {}
    for _, db in databases(native):
        db.row_factory = sqlite3.Row
        for row in db.execute("SELECT * FROM WavesStaminaRecord ORDER BY id"):
            values = dict(row)
            sources.setdefault((values["user_id"], values["bot_id"]), []).append(values)
            assert not values["user_email"] and values["uid"] in ROLES
    assert set(sources) == set(OWNERS)
    assert all(len(v) == len(ROLES) for v in sources.values())
    copied = []
    for p, db in databases(loader):
        owners = db.execute("SELECT user_id,bot_id FROM WavesBind").fetchall()
        if not owners:
            continue
        owner, = owners
        assert owner in sources and owner not in copied
        with closing(sqlite3.connect(p)) as writer, writer:
            assert writer.execute("SELECT count(*) FROM WavesStaminaRecord").fetchone() == (0,)
            for row in sources[owner]:
                keys = list(row)
                assert all(k.isidentifier() for k in keys)
                writer.execute(f'INSERT INTO WavesStaminaRecord ({",".join(keys)}) '
                               f'VALUES ({",".join("?" for _ in keys)})', tuple(row.values()))
        copied.append(owner)
    assert set(copied) == set(OWNERS)
    native_state, loader_state = snapshot(native), snapshot(loader)
    assert business_state(native_state) == business_state(loader_state)
    assert native_state["full_row_fingerprints"]["WavesStaminaRecord"] == loader_state["full_row_fingerprints"]["WavesStaminaRecord"]


async def child(key, mode, work, libraries, stack, lifecycle, *_):
    phase = int(os.environ[PHASE])
    if mode == "native":
        runpy.run_path(str(contract.ROOT / "worker/worker_storage.py"))["install_write_guard"](work, work / "data")
    else:
        lifecycle["resource_broker"] = contract.install_loader_io(stack, work)
    sys.addaudithook(contract.offline)
    offline_startup(stack)
    runtime = (
        contract.loader(work, key, lifecycle) if mode == "loader" else
        contract.native(work, contract.LOCK[key]["package"], libraries, lifecycle)
    )
    cases = []
    before = snapshot(work)
    async with runtime as (send, handlers):
        assert any(s.endswith(".send_waves_bind_uid_msg") for s in handlers)
        from gsuid_core.sv import SV

        model = next(m.WavesStaminaRecord for name, m in sys.modules.items()
                     if name.endswith(".utils.database.models") and hasattr(m, "WavesStaminaRecord"))
        # Observe the fixed callers' catch blocks too. A decorator may refuse
        # before the method body starts, leaving no exception in its own frame.
        catch_sites = {
            ("utils/database/models.py", "delete_uid", 172),
            ("wutheringwaves_user/__init__.py", "send_waves_bind_uid_msg", 350),
        }
        fixture = SV("Synthetic earlier Waves stamina observations", area="DIRECT")

        @fixture.on_prefix("localrecordfixture", prefix=False, block=True)
        async def seed(bot, ev):
            assert phase == 1 and (ev.user_id, ev.bot_id) in OWNERS and ev.text.strip() in ROLES
            role = ev.text.strip()
            try:
                result = await model.upsert_stamina_query(
                    ev.user_id, ev.bot_id, "fixture", role, 1234, ROLES.index(role) + 1, True
                )
            except Exception as exc:
                result = type(exc).__name__
            await bot.send(json.dumps(result))

        async def call(label, owner, text):
            failures = []
            caught = []

            def trace(frame, event, arg):
                name = frame.f_code.co_name
                if name not in {"upsert_stamina_query", "delete_by_uid", "delete_by_user", "delete_uid", "send_waves_bind_uid_msg"}:
                    return None
                filename = frame.f_code.co_filename.replace(chr(92), "/")
                if name in {"delete_uid", "send_waves_bind_uid_msg"}:
                    if event == "line" and any(name == func and frame.f_lineno == line and
                                               filename.endswith(path) for path, func, line in catch_sites):
                        caught.append(name)
                    return trace
                if not filename.endswith("utils/database/models.py"):
                    return None
                if event == "exception" and isinstance(arg[1], Exception) and not isinstance(arg[1], StopIteration):
                    failures.append([frame.f_code.co_name, type(arg[1]).__name__])
                return trace

            sys.settrace(trace)
            try:
                parts = await send(owner[0], text, len(cases) + 1, owner[1])
            finally:
                sys.settrace(None)
            cases.append({"case": label, "parts": parts, "state": snapshot(work),
                          "handler_exceptions": failures, "caught_cleanup": caught})

        if phase == 1:
            for owner in OWNERS:
                for role in ROLES:
                    await call("bind", owner, "ww绑定" + role)
                    await call("persist", owner, "localrecordfixture " + role)
        elif phase == 2:
            await call("single", OWNERS[0], "ww删除" + ROLES[0])
            await call("repeat", OWNERS[0], "ww删除" + ROLES[0])
            await call("all", OWNERS[0], "ww删除全部特征码")
        else:
            await call("view", OWNERS[0], "ww查看")
    return {"phase": phase, "pid": os.getpid(), "before": before, "after": snapshot(work),
            "cases": cases, "lifecycle": lifecycle}


def run(args, root):
    package = args.package.resolve()
    assert sha256(package.read_bytes()).hexdigest() == args.sha256
    with ZipFile(package) as archive:
        exe, worker, digest, source, source_sha, _ = ast.literal_eval(
            archive.read("packages/sayu_loader/sayu/runtime.py").decode().split("=", 1)[1]
        )["waves"]
    assert sha256(Path(worker).read_bytes()).hexdigest() == digest
    assert sha256(Path(source).read_bytes()).hexdigest() == source_sha == contract.LOCK["waves"]["snapshot_sha256"]
    baseline = args.expect_legacy_gap
    if baseline:
        assert digest == BASELINE_WORKER
    libs = (Path(exe).parent.parent / "Lib/site-packages" if os.name == "nt"
            else next((Path(exe).parent.parent / "lib").glob("python*/site-packages")))
    results = {key: [] for key in ("native", "loader")}
    seeded_from_native = False
    for phase in (1, 2, 3):
        for side in results:
            work = root / side
            if phase == 1:
                work.mkdir()
                if side == "native":
                    reference = copy_reference(contract.LOCAL / "reference", work)
                else:
                    (work / "worker.pyz").write_bytes(Path(worker).read_bytes())
                with ZipFile(source) as archive:
                    archive.extractall(work / ("gsuid_core/plugins" if side == "native" else "plugins"))
                (work / "home").mkdir()
            env = {k: v for k, v in os.environ.items() if k.upper() in
                   {"SYSTEMROOT", "WINDIR", "LANG", "PATH", "PROCESSOR_ARCHITECTURE", "PROCESSOR_ARCHITEW6432"}}
            env.update({k: str(work / "home") for k in
                        ("HOME", "USERPROFILE", "TEMP", "TMP", "APPDATA", "LOCALAPPDATA", "XDG_CACHE_HOME")})
            env[PHASE] = str(phase)
            out = work / f"phase-{phase}.json"
            subprocess.run([sys.executable if side == "native" else exe, "-IB", "-X", "utf8", __file__,
                            "--child", "--profile", "waves", "--mode", side, "--libraries", str(libs),
                            "--output", str(out)], cwd=work, env=env, check=True, timeout=180)
            results[side].append(read(out))
        if phase == 1:
            native, loader = (results[side][0]["after"] for side in ("native", "loader"))
            assert len(native["rows"]) == 6 and loader["binds"] == native["binds"]
            if not loader["rows"]:
                import_native_rows(root / "native", root / "loader")
                seeded_from_native = True
            else:
                assert business_state(loader) == business_state(native)
    native, loader = results.values()
    assert native[1]["before"] == native[0]["after"]
    assert business_state(native[1]["before"]) == business_state(loader[1]["before"])
    assert [len(c["state"]["rows"]) for c in native[1]["cases"]] == [5, 5, 4]
    for record in native[0]["cases"]:
        if record["case"] == "persist":
            assert record["parts"] == [{"text": "true"}]
    for left, right in zip(native[1]["cases"], loader[1]["cases"], strict=True):
        assert left["parts"] == right["parts"] and left["state"]["binds"] == right["state"]["binds"]
        assert all(row in right["state"]["rows"] for row in left["state"]["rows"])
        foreign = [row for row in native[0]["after"]["rows"] if tuple(row[:2]) != OWNERS[0]]
        assert [row for row in left["state"]["rows"] if tuple(row[:2]) != OWNERS[0]] == foreign
        assert [row for row in right["state"]["rows"] if tuple(row[:2]) != OWNERS[0]] == foreign
    for phases in results.values():
        assert len({p["pid"] for p in phases}) == 3
        assert phases[1]["after"] == phases[2]["before"] == phases[2]["after"]
        original = phases[1]["before"]["full_row_fingerprints"]
        for record in [*phases[1]["cases"], *phases[2]["cases"]]:
            for table, rows in original.items():
                expected = [r for r in rows if tuple(r[:2]) != OWNERS[0]]
                assert len(expected) == (2 if table == "WavesBind" else 4)
                actual = record["state"]["full_row_fingerprints"][table]
                assert [r for r in actual if tuple(r[:2]) != OWNERS[0]] == expected
    assert all(not c["handler_exceptions"] and not c["caught_cleanup"] for c in native[1]["cases"])
    if baseline:
        assert seeded_from_native and [len(c["state"]["rows"]) for c in loader[1]["cases"]] == [6, 6, 6]
        assert all(c["parts"] == [{"text": '"Unsupported"'}] for c in loader[0]["cases"] if c["case"] == "persist")
        assert [c["handler_exceptions"] for c in loader[1]["cases"]] == [
            [["delete_by_uid", "DatabaseError"]], [], [["delete_by_user", "DatabaseError"]]
        ]
        assert [c["caught_cleanup"] for c in loader[1]["cases"]] == [["delete_uid"], [], ["send_waves_bind_uid_msg"]]
    else:
        assert all(business_state(a["state"]) == business_state(b["state"]) for a,b in zip(native[1]["cases"], loader[1]["cases"], strict=True))
        assert all(not c["handler_exceptions"] and not c["caught_cleanup"] for c in loader[1]["cases"])
    creation = {
        side: [c["parts"][0]["text"] for c in phases[0]["cases"] if c["case"] == "persist"]
        for side, phases in results.items()
    }
    return {"package": args.sha256, "worker": digest, "source": source_sha, "reference": reference,
            "creation_results": creation, "synthetic_legacy_rows_imported": seeded_from_native, **results}


if __name__ == "__main__":
    if "--child" in sys.argv:
        contract.child = child
        contract.main()
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--package", type=Path, required=True)
        parser.add_argument("--sha256", required=True)
        parser.add_argument("--expect-legacy-gap", action="store_true")
        parser.add_argument("--output", type=Path, required=True)
        args = parser.parse_args()
        with TemporaryDirectory(dir=contract.LOCAL) as tmp:
            receipt = run(args, Path(tmp))
        args.output.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf8")
