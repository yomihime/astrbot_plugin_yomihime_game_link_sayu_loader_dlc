"""Verify task-bound ORM startup and write cancellation using a supplied worker."""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import sys
import tempfile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline


async def verify(worker, *, baseline):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    from sqlalchemy import text
    import sayu_compat
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from service_settings import management_scope

    with tempfile.TemporaryDirectory(prefix="sayu-orm-life-") as directory:
        work = Path(directory)
        data = work / "data"
        sayu_compat.install("LifecycleProbe", "probe", data, source_root=work)
        runtime = PluginRuntime(data)
        runtime.install(work, "LifecycleProbe")
        from gsuid_core.server import on_core_start
        from gsuid_core.utils.database import base_models as base

        @base.with_session
        async def save(cls, session, label):
            await session.execute(text("INSERT INTO probe VALUES (:label)"), {"label": label})

        @base.with_read_session
        async def read(cls, session):
            return sorted((await session.execute(text("SELECT label FROM probe"))).scalars())

        @base.with_session_budget(0.15)
        async def grace(cls, session):
            await save(None, "budget-grace")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return "grace completed"

        async def denied_read():
            try:
                await read(None)
            except Unsupported:
                return True
            return False

        def owner(actor):
            return binding_scope(actor, "fixture-adapter", True, writable=True)

        both = asyncio.Barrier(2)
        finished = []
        detached_checks = []

        def add_hook(label):
            @on_core_start()
            async def hook():
                await asyncio.wait_for(both.wait(), timeout=2)
                if not baseline:
                    detached_checks.append(await asyncio.create_task(denied_read()))
                await save(None, label)
                finished.append(label)

        add_hook("start-a")
        add_hook("start-b")
        with management_scope(writable=True):
            async with runtime.orm.startup():
                runtime.orm.migrations.append("CREATE TABLE IF NOT EXISTS probe (label TEXT PRIMARY KEY)")
                await runtime.orm.migrate()
                await runtime.run_hooks("start", runtime.start_hooks)
                assert sorted(finished) == ["start-a", "start-b"] and not runtime.hook_errors
                assert await grace(None) == "grace completed"
                assert await read(None) == ["budget-grace", "start-a", "start-b"]
                if not baseline:
                    assert detached_checks == [True, True]

        # Run before creating owner databases. Reconciling existing files on startup exit
        # takes the same writer held by the deliberately suspended hook below.
        if not baseline:
            # Native hook dispatch may return on the first failing sibling.
            # The sibling's pending transaction must still obey the root lifespan.
            from plugin_runtime import Hook

            inserted = asyncio.Event()
            leave = asyncio.Event()
            rejected = asyncio.Event()

            @base.with_session
            async def remaining_write(cls, session):
                await save(None, "late-startup")
                inserted.set()
                await leave.wait()

            async def blocked_hook():
                try:
                    await remaining_write(None)
                except Unsupported:
                    rejected.set()

            async def failed_hook():
                await inserted.wait()
                raise ValueError("synthetic hook failure")

            with management_scope(writable=True):
                async with runtime.orm.startup():
                    hooks = {Hook(0, blocked_hook), Hook(0, failed_hook)}
                    await runtime.run_hooks("fixture_failure", hooks)
                    assert runtime.hook_errors["fixture_failure"] == "ValueError"
            leave.set()
            await asyncio.wait_for(rejected.wait(), timeout=5)
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    assert await read(None) == ["budget-grace", "start-a", "start-b"]


        with owner("first"):
            assert await grace(None) == "grace completed"
        with owner("other"):
            assert await read(None) == []

        entered = asyncio.Event()
        handled = asyncio.Event()
        revoked = asyncio.Event()

        @base.with_session
        async def cancelled(cls, session, outer_write):
            if outer_write:
                await session.execute(text("INSERT INTO probe VALUES ('outer-pending')"))
            await save(None, "pending")
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                handled.set()
                if not baseline:
                    try:
                        await session.execute(text("SELECT label FROM probe"))
                    except Unsupported:
                        revoked.set()
                return "handled"

        async def dispatch(actor, outer_write):
            with owner(actor):
                await cancelled(None, outer_write)

        async def cancel_write(actor, outer_write):
            for flag in (entered, handled, revoked):
                flag.clear()
            task = asyncio.create_task(dispatch(actor, outer_write))
            await asyncio.wait_for(entered.wait(), timeout=5)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("caller cancellation was lost")
            assert handled.is_set()
            assert baseline or revoked.is_set()

        await cancel_write("first", False)
        with owner("first"):
            after_cancel = await read(None)
            # In the pinned SQLite driver the first SAVEPOINT starts the
            # transaction. Its RELEASE commits the nested write before cancel.
            expected = ["budget-grace", "pending"]
            assert after_cancel == expected
            await save(None, "after-cancel")
        with owner("first"):
            assert await read(None) == sorted(["after-cancel", *expected])
        with owner("other"):
            assert await read(None) == []
        if not baseline:
            # An earlier outer DML keeps both writes pending until cancellation.
            await cancel_write("rollback", True)
            with owner("rollback"):
                assert await read(None) == []
        return {
            "registered_hooks": sorted(finished),
            "startup_budget_grace": True,
            "owner_budget_grace": True,
            "owner_isolation": True,
            "isolated_hook_children_denied": None if baseline else len(detached_checks),
            "retired_startup_transaction_rolled_back": None if baseline else True,
            "external_cancel_pending_persisted": "pending" in after_cancel,
            "external_cancel_outer_and_nested_rolled_back": None if baseline else True,
            "external_cancel_cleanup_read_rejected": None if baseline else revoked.is_set(),
            "reopen_after_cancel": True,
        }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--worker", required=True, type=Path)
    p.add_argument("--sha256", required=True)
    p.add_argument("--output", required=True, type=Path)
    p.add_argument("--baseline", action="store_true", help="Run ordinary behavior controls on historical archives.")
    args = p.parse_args()
    digest = hashlib.sha256(args.worker.read_bytes()).hexdigest()
    if digest != args.sha256:
        p.error("worker SHA-256 mismatch")
    receipt = asyncio.run(verify(args.worker.resolve(), baseline=args.baseline))
    args.output.write_text(json.dumps(dict(worker_sha256=digest, **receipt), indent=2), encoding="utf-8")
