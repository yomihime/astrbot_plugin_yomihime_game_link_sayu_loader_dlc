"""Exercise the pinned SQLite binding upsert and the same calls on a sealed worker.

The hashed worker and native reference each get a new directory and fresh
processes for writes, boundary checks and reopens. Use --expect-legacy only to
require the historical missing method.
"""

import argparse
import asyncio
from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support import reference as current_reference
from contracts.support.native_contract import REFERENCE_COMMIT, copy_reference, offline


OWNERS = (("a", "x"), ("b", "x"), ("a", "y"))


async def exercise(side, phase, worker, legacy):
    sys.addaudithook(offline)
    home = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(home))
        from gsuid_core.utils.database import base_models
        from gsuid_core.utils.database.models import GsBind

        await base_models.init_database()
        async with base_models.engine.begin() as conn:
            await conn.run_sync(GsBind.__table__.create, checkfirst=True)

        def scope(pair, write=True, *, private=True, account=True):
            return nullcontext()
    else:
        sys.path.insert(0, str(worker))
        from plugin_bindings import binding_scope
        from plugin_runtime import PluginRuntime
        from sayu_compat import install
        from service_settings import management_scope

        data = home / "data"
        data.mkdir(exist_ok=True)
        install("Example", "ex", data, source_root=home)
        runtime = PluginRuntime(data)
        runtime.install(home, "Example")
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
        from gsuid_core.utils.database.models import GsBind

        def scope(pair, write=True, *, private=True, account=True):
            return binding_scope(
                *pair, private, writable=write, account_records=account
            )

    from sqlalchemy import inspect

    async def rows():
        all_rows = []
        for owner in OWNERS:
            with scope(owner):
                records = await GsBind.select_data_list(*owner) or []
                all_rows.extend(row.model_dump() for row in records)
        return sorted(all_rows, key=lambda r: r["id"])

    def obj(pair=OWNERS[0], **kw):
        return GsBind(user_id=pair[0], bot_id=pair[1], **kw)

    async def put(items, fields=("uid",), index=("id",)):
        return await GsBind.batch_insert_data_with_update(
            items, list(fields), list(index) if index is not None else None
        )

    def digest(rows):
        return sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()

    cases = {}

    async def failure(label, items, fields=("uid",), index=("id",)):
        try:
            await put(items, fields, index)
        except Exception as e:
            cases[label] = type(e).__name__
        else:
            raise AssertionError("unexpected upsert success: " + label)

    before = await rows()
    if phase == "write":
        assert not before
        for n, pair in enumerate(OWNERS):
            with scope(pair):
                await GsBind.batch_insert_data(
                    [obj(pair, uid="orig-" + str(n), sr_uid="rail", group_id="group")]
                )
        initial = await rows()
        assert len(initial) == 3
        ident = initial[0]["id"]
        historical = legacy and side == "loader"
        with scope(OWNERS[0]):
            if historical:
                await failure("empty", [])
                await failure("new", [obj(uid="new")])
                await failure("existing", [obj(id=ident, uid="change")])
                assert set(cases.values()) == {"NotImplementedError"}
            else:
                assert await put([], ["not-a-field"], ["not-an-index"]) is None
                item = obj(uid="new")
                assert inspect(item).transient
                assert await put([item, item]) is None
                assert inspect(item).transient and item.id is None
                assert await put([item]) is None
                created = await rows()
                assert [r["uid"] for r in created[3:]] == ["new"] * 3
                cases["repeat_transient"] = {
                    "inserts": 3,
                    "object_id": item.id,
                    "transient": True,
                }
                specified = obj(
                    id=ident, uid="next", sr_uid="ignored", group_id="ignored"
                )
                assert await put([specified]) is None
                after = await rows()
                assert after[0] == {**initial[0], "uid": "next"}
                assert after[1:3] == initial[1:] and inspect(specified).transient
                assert await put([obj(id=ident)], ["uid"]) is None
                assert (await rows())[0] == {**initial[0], "uid": None}
                assert await put([obj(id=ident, uid="reset")]) is None
                assert await put([obj(id=ident, uid=None)]) is None
                assert (await rows())[0] == {**initial[0], "uid": None}
                cases["excluded_omitted_and_null"] = True
                # Both objects conflict with the same id within one executemany.
                assert (
                    await put(
                        [obj(id=ident, sr_uid="first"), obj(id=ident, sr_uid="last")],
                        ["sr_uid"],
                    )
                    is None
                )
                assert (await rows())[0] == {
                    **initial[0],
                    "uid": None,
                    "sr_uid": "last",
                }
                stable = await rows()
                await failure("unknown_update_field", [obj(uid="bad")], ["missing"])
                await failure("empty_update_fields", [obj(uid="bad")], [])
                await failure(
                    "nonunique_index", [obj(uid="bad")], index=["user_id", "bot_id"]
                )
                await failure(
                    "unknown_index", [obj(uid="bad")], index=["unknown_index"]
                )
                assert await rows() == stable
                # Malformed primary key cannot be stored as a SQLite INTEGER PRIMARY KEY.
                # Every test object below belongs to the same owner and adapter.
                invalid = obj(id="bad-id", uid="invalid")
                await failure("first_chunk", [obj(uid="rolled-back"), invalid])
                assert await rows() == stable
                await failure(
                    "second_chunk",
                    [obj(uid="chunk-" + str(i)) for i in range(400)]
                    + [obj(uid="rolled-back"), invalid],
                )
                final = await rows()
                assert final[: len(stable)] == stable
                assert [r["uid"] for r in final[len(stable) :]] == [
                    "chunk-" + str(i) for i in range(400)
                ]
                cases["chunk_rows"] = 400
                if side == "native":
                    assert {
                        k: cases[k]
                        for k in (
                            "unknown_update_field",
                            "empty_update_fields",
                            "nonunique_index",
                            "unknown_index",
                            "first_chunk",
                            "second_chunk",
                        )
                    } == {
                        "unknown_update_field": "KeyError",
                        "empty_update_fields": "ValueError",
                        "nonunique_index": "OperationalError",
                        "unknown_index": "OperationalError",
                        "first_chunk": "IntegrityError",
                        "second_chunk": "IntegrityError",
                    }

        if side == "loader" and not historical:
            stable = await rows()
            for owner in OWNERS[1:]:
                with scope(owner):
                    try:
                        await put([obj(uid="unrelated")])
                    except (NotImplementedError, PermissionError):
                        pass
                    else:
                        raise AssertionError("mismatched declared owner was accepted")
                with scope(OWNERS[0]):
                    other_row = next(
                        r for r in initial if (r["user_id"], r["bot_id"]) == owner
                    )
                    try:
                        await put([obj(id=other_row["id"], uid="unrelated")])
                    except (NotImplementedError, PermissionError):
                        pass
                    else:
                        raise AssertionError("foreign physical row was accepted")
            assert await rows() == stable
            cases["foreign_owner_and_adapter_denials"] = 4
        if not legacy:
            # Backup records can carry SQLModel's explicit null primary key.
            # Read them back through the same game columns used by the callers.
            owner = ("import-reader", "adapter")
            uids = (("100000001", "800000002"), ("100000003", "800000004"))
            with scope(owner, write=False):
                for uid, sr_uid in uids:
                    values = obj(owner, uid=uid, sr_uid=sr_uid).model_dump()
                    assert values["id"] is None
                    assert await GsBind.full_insert_data(**values) == 0
                records = await GsBind.select_data_list(*owner)
                assert records and len(records) == 2
                assert 0 < records[0].id < records[1].id
                assert [(row.uid, row.sr_uid) for row in records] == list(uids)
                selected = [
                    await GsBind.get_uid_by_game(*owner, game)
                    for game in (None, "sr")
                ]
                assert selected == list(uids[0])
                cases["full_insert_unassigned_id"] = {
                    "allocated_ids": [row.id for row in records],
                    "selected": selected,
                }

    if phase == "boundaries" and not (legacy and side == "loader"):
        with scope(OWNERS[0]):
            # SQLite also accepts an omitted conflict target and the mapped
            # table's id column, beyond the reference annotation List[str].
            for n, index in enumerate((None, [GsBind.id], [GsBind.__table__.c.id])):
                uid = f"target-{n}"
                assert (
                    await put([obj(id=before[0]["id"], uid=uid)], index=index) is None
                )
                after_target = await rows()
                assert after_target == [{**before[0], "uid": uid}, *before[1:]]
            await failure("empty_index", [obj(id=before[0]["id"])], index=[])
            assert cases["empty_index"] == "OperationalError"
            # A single-use iterator is consumed by the first real chunk. The
            # second has no update columns, so only the earlier 400 commit.
            update_fields = iter(("uid",))
            same_key = [obj(id=before[0]["id"], uid=f"iter-{i}") for i in range(401)]
            try:
                await GsBind.batch_insert_data_with_update(
                    same_key, update_fields, ["id"]
                )
            except ValueError as error:
                cases["exhausted_update_key"] = type(error).__name__
            else:
                raise AssertionError("later chunk reused an exhausted update_key")
            assert await rows() == [{**before[0], "uid": "iter-399"}, *before[1:]]
            await put([obj(id=before[0]["id"], uid=before[0]["uid"])])
            assert await rows() == before
            cases["sqlite_conflict_targets"] = [
                "omitted",
                "mapped_attribute",
                "mapped_column",
            ]

        # Cancel the actual public coroutine after its real first chunk returns
        # and before it can submit the next chunk. No SQL or result is replaced.
        committed = asyncio.Event()
        original = GsBind._upsert_chunk

        async def pause_after_commit(cls, items, fields, index):
            result = await original(items, fields, index)
            if len(items) == 400:
                committed.set()
                await asyncio.Event().wait()
            return result

        async def request():
            with scope(OWNERS[0]):
                await put([obj(uid=f"cancel-{i}") for i in range(401)])

        with patch.object(GsBind, "_upsert_chunk", classmethod(pause_after_commit)):
            task = asyncio.create_task(request())
            barrier = asyncio.create_task(committed.wait())
            try:
                await asyncio.wait((task, barrier), return_when=asyncio.FIRST_COMPLETED)
                if task.done():
                    await task
                    raise AssertionError("upsert finished without a 400-row chunk")
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                else:
                    raise AssertionError("caller cancellation did not propagate")
            finally:
                barrier.cancel()
                await asyncio.gather(barrier, return_exceptions=True)
        stable = await rows()
        assert stable[: len(before)] == before
        assert [row["uid"] for row in stable[len(before) :]] == [
            f"cancel-{i}" for i in range(400)
        ]
        cases["cancel_after_first_commit"] = 400
        first_id = before[0]["id"]
        with scope(OWNERS[0], write=False):
            unchanged_group = obj(
                id=first_id, uid="updated", group_id=stable[0]["group_id"]
            )
            assert await put([unchanged_group], ["group_id", "uid"]) is None
            assert (
                await put(
                    [obj(uid="without-group", group_id=None)], ["group_id", "uid"]
                )
                is None
            )
            now = await rows()
            assert now[:-1] == [{**stable[0], "uid": "updated"}, *stable[1:]]
            assert now[-1]["uid"] == "without-group" and now[-1]["group_id"] is None
            stable = now
        cases["same_group_and_new_null_group_sha256"] = digest(stable)
        new_id = stable[-1]["id"] + 20
        if side == "native":
            await put([obj(id=new_id, uid="explicit")])
            final = await rows()
            assert final[:-1] == stable
            assert (final[-1]["id"], final[-1]["uid"]) == (new_id, "explicit")
            cases["explicit_fresh_id"] = "inserted"
        else:
            from gsuid_core.utils.database import base_models

            # Binding an existing group is separate from the private account
            # grant, including when a missing input would clear the group.
            with scope(OWNERS[0], write=False):
                for label, items, fields in (
                    (
                        "replace_group",
                        [obj(id=first_id, group_id="other")],
                        ["group_id"],
                    ),
                    ("clear_group", [obj(id=first_id)], ["group_id"]),
                    ("insert_with_group", [obj(uid="new", group_id="other")], ["uid"]),
                ):
                    await failure(label, items, fields)
                ignored = obj(id=first_id, group_id="ignored", uid=stable[0]["uid"])
                assert await put([ignored]) is None
            for label, flags in (
                ("read_only", dict(write=False, account=False)),
                ("management_without_account", dict(write=True, account=False)),
                ("group_channel", dict(private=False)),
            ):
                with scope(OWNERS[0], **flags):
                    await failure(label, [obj(id=first_id, uid="rejected")])
            with scope(OWNERS[0]):
                async with base_models.engine.begin():
                    await failure("outer_transaction", [obj(uid="nested")])
                await failure("explicit_fresh_id", [obj(id=new_id, uid="explicit")])
            for label in (
                "replace_group",
                "clear_group",
                "insert_with_group",
                "read_only",
                "management_without_account",
                "group_channel",
                "outer_transaction",
                "explicit_fresh_id",
            ):
                assert cases[label] == "MissingPort", label
            assert await rows() == stable
    after = await rows()
    if side == "native":
        await base_models.engine.dispose()
    return {
        "pid": os.getpid(),
        "before_count": len(before),
        "after_count": len(after),
        "before_rows_sha256": digest(before),
        "after_rows_sha256": digest(after),
        "cases": cases,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--current", action="store_true", help="verify and use the current SDK reference")
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--worker-sha256", required=True)
    parser.add_argument("--loader-python", type=Path, required=True)
    parser.add_argument("--expect-legacy", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--child", choices=("native", "loader"))
    phase_names = ("write", "reopen", "boundaries", "final_reopen")
    parser.add_argument("--phase", choices=phase_names)
    args = parser.parse_args()
    worker = args.worker.resolve()
    assert sha256(worker.read_bytes()).hexdigest() == args.worker_sha256
    if args.child:
        result = asyncio.run(
            exercise(args.child, args.phase, worker, args.expect_legacy)
        )
    else:
        result = {
            "reference": current_reference.COMMIT if args.current else REFERENCE_COMMIT,
            "worker": args.worker_sha256,
            "expect_legacy": args.expect_legacy,
        }
        with tempfile.TemporaryDirectory(prefix="binding-upsert-") as tmp:
            root = Path(tmp)
            if args.current:
                verify, checkout = current_reference.copy_reference, current_reference.REFERENCE
            else:
                verify = copy_reference
                checkout = Path(__file__).resolve().parents[3] / ".sayu-local/reference"
            result["reference_verification"] = verify(args.reference or checkout, root / "native")
            (root / "loader").mkdir()
            for side in ("native", "loader"):
                phases = []
                for phase in phase_names:
                    exe = (
                        args.loader_python.resolve()
                        if side == "loader"
                        else sys.executable
                    )
                    output = root / f"{side}-{phase}.json"
                    env = {
                        k: v
                        for k, v in os.environ.items()
                        if k.upper() in {"WINDIR", "SYSTEMROOT", "LANG"}
                    }
                    env.update(
                        TMP=str(root / side),
                        TEMP=str(root / side),
                        TMPDIR=str(root / side),
                    )
                    subprocess.run(
                        [
                            exe,
                            "-IB",
                            "-X",
                            "utf8",
                            Path(__file__).resolve(),
                            "--child",
                            side,
                            "--phase",
                            phase,
                            "--worker",
                            worker,
                            "--worker-sha256",
                            args.worker_sha256,
                            "--loader-python",
                            exe,
                            "--output",
                            output,
                            *(["--expect-legacy"] if args.expect_legacy else []),
                        ],
                        cwd=root / side,
                        env=env,
                        check=True,
                        timeout=120,
                    )
                    phases.append({"phase": phase, **json.loads(output.read_bytes())})
                first, second, boundaries, final_read = phases
                assert first["pid"] != second["pid"]
                assert (
                    first["after_rows_sha256"]
                    == second["before_rows_sha256"]
                    == second["after_rows_sha256"]
                    == boundaries["before_rows_sha256"]
                )
                assert (
                    boundaries["after_rows_sha256"]
                    == final_read["before_rows_sha256"]
                    == final_read["after_rows_sha256"]
                )
                result[side] = phases
            if not args.expect_legacy:
                assert (
                    result["native"][0]["after_rows_sha256"]
                    == result["loader"][0]["after_rows_sha256"]
                )
                for label, observed in result["native"][0]["cases"].items():
                    assert result["loader"][0]["cases"][label] == observed, label
                assert (
                    result["native"][2]["cases"]["same_group_and_new_null_group_sha256"]
                    == result["loader"][2]["cases"][
                        "same_group_and_new_null_group_sha256"
                    ]
                )
    args.output.write_text(json.dumps(result, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
