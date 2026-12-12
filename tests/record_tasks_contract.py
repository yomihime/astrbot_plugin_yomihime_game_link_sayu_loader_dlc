"""Exercise task ownership through a loaded plugin and a real SQLite worker ORM."""

import argparse
import asyncio
from contextlib import closing
from pathlib import Path
from shutil import copyfile
import sqlite3
import sys
from tempfile import TemporaryDirectory


async def check(worker, folder):
    sys.path.insert(0, str(worker))
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import dispatch, install
    from service_settings import management_scope
    from worker_storage import install_offline_guard

    install_offline_guard()

    plugin, actor, adapter = "Observatory", "reader", "platform"
    source = folder / "plugins"
    source.mkdir()
    current_data = folder / "first"
    current_data.mkdir()
    install(plugin, "", current_data, source_root=source)
    runtime = PluginRuntime(current_data)
    runtime.install(source, plugin)
    from gsuid_core.sv import SV
    from gsuid_core.utils.database.base_models import BaseModel, engine, with_read_session, with_session
    from sqlalchemy import select
    from sqlmodel import Field

    cancel_in_transaction = asyncio.Event()
    read_case = "matched"

    class ObservationNote(BaseModel, table=True):
        __module__ = "plugins.Observatory.records"
        label: str = Field(default="")

    class TideReading(BaseModel, table=True):
        __module__ = "plugins.Observatory.records"
        uid: str = Field(default="")
        depth: int = Field(default=0)

        @classmethod
        @with_read_session
        async def check_depth(cls, session, user_id, bot_id, uid, depth):
            # Same signature as a writable record, but no indexed account
            # mapping and no write-scoped lookup to authorize a generic read.
            return (await session.execute(select(cls.depth))).scalars().all()

        @classmethod
        @with_session
        async def inspect_reading(cls, session, user_id, bot_id, uid, depth):
            def reading(role):
                return select(cls).where(cls.user_id == user_id, cls.bot_id == bot_id, cls.uid == role)

            if read_case == "other-table":
                return (await session.execute(select(ObservationNote.label))).scalars().all()
            stmt = reading("beta" if read_case == "other-role" else uid)
            row = (await session.execute(stmt)).scalars().first()
            if read_case == "extra-query":
                return (await session.execute(reading("beta"))).scalars().first().depth
            if read_case == "caught-query":
                try:
                    await session.execute(select(ObservationNote.label))
                except Unsupported:
                    pass
            return row.depth

        @classmethod
        @with_session
        async def observe(cls, session, user_id, bot_id, uid, depth):
            stmt = select(cls).where(cls.uid == uid, cls.user_id == user_id, cls.bot_id == bot_id)
            row = (await session.execute(stmt)).scalars().first()
            if row is None:
                row = cls(user_id=user_id, bot_id=bot_id, uid=uid)
            row.depth = depth
            session.add(row)
            if uid == "nested-probe":
                assert await asyncio.gather(denied(lookup())) == ["denied"]
            if uid == "cancelled":
                cancel_in_transaction.set()
                await asyncio.Future()
            return depth

    class TideRole(BaseModel, table=True):
        __module__ = "plugins.Observatory.records"
        uid: str = Field(default="", index=True)
        label: str = Field(default="")

        @classmethod
        @with_read_session
        async def check_nested(cls, session, user_id, bot_id, uid):
            assert await asyncio.gather(denied(lookup())) == ["denied"]
            return await denied(save("read-spawned-write", 80))

        @classmethod
        @with_session
        async def create(cls, session, user_id, bot_id, uid):
            session.add(cls(user_id=user_id, bot_id=bot_id, uid=uid, label="local-fixture"))

        @classmethod
        @with_session
        async def lookup(cls, session, user_id, bot_id, uid):
            stmt = select(cls).where(cls.uid == uid, cls.user_id == user_id, cls.bot_id == bot_id)
            row = (await session.execute(stmt)).scalars().first()
            return row.label if row is not None else None

    async def migrate(instance):
        with management_scope(writable=True):
            async with instance.orm.startup():
                await instance.orm.migrate()

    await migrate(runtime)
    with binding_scope(actor, adapter, True, account_records=True):
        await TideRole.create(actor, adapter, "seed")
        owner_path = runtime.orm.access().path
    with closing(sqlite3.connect(owner_path)) as db, db:
        db.execute(
            f'INSERT INTO "{ObservationNote.__table__.name}" (user_id,bot_id,label) VALUES (?,?,?)',
            (actor, adapter, "private-note"),
        )

    def save(role, value, *, owner=actor, bot=adapter):
        return TideReading.observe(owner, bot, role, value)

    def lookup():
        return TideRole.lookup(actor, adapter, "seed")

    def rows(data):
        table = TideReading.__table__.name
        collected = []
        for path in data.rglob("*.sqlite3"):
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                present = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone()
                if present:
                    collected.extend(db.execute(f'SELECT uid,depth,user_id,bot_id FROM "{table}"'))
        return sorted(collected)

    async def denied(operation):
        try:
            await operation
        except Unsupported:
            return "denied"
        raise AssertionError("unowned ORM operation unexpectedly completed")

    class BranchFailure(Exception):
        pass

    async def role_reads():
        import base64
        import json
        from queue import Queue
        from types import SimpleNamespace
        from unittest.mock import patch

        import player_http as channel
        from gsuid_core.utils.database.models import GsUID
        from plugin_mys import _overseas_proof_intent

        origin = "https://bbs-api-os.hoyolab.com"
        note = origin + "/game_record/genshin/api/dailyNote"
        card = origin + "/game_record/card/wapi/getGameRecordCard"
        query = {"role_id": "600000001", "server": "os_usa"}
        requests, replies = [], Queue()
        started = asyncio.Event()
        drained, queued = asyncio.Event(), asyncio.Event()
        late = []

        def respond(frame):
            body = base64.b64encode(str(frame["seq"]).encode()).decode()
            replies.put(json.dumps(dict(invocation=frame["invocation"], source=frame["player_get"],
                                        seq=frame["seq"], body=body)).encode() + b"\n")

        def send(frame):
            requests.append(frame)
            if len(requests) == 3:
                started.set()
            else:
                respond(frame)

        def read():
            return channel.read_account(note, query, "42", "synthetic")

        async def nested():
            assert not channel.has_player_lease() and channel.has_role_read_lease()
            assert not parent_proof.current()
            uid = query["role_id"]
            assert await GsUID.get_main_uid(uid, "gs") == uid
            assert await GsUID.uid_exist(uid, "gs") is None
            proof = _overseas_proof_intent()
            assert proof.current()
            await denied(channel.read_account(card, {"uid": "42"}, "42", "synthetic"))
            await denied(channel.exchange_player_reference("session", "42", "synthetic"))
            await asyncio.create_task(denied(read()))
            (result,) = await asyncio.gather(read())
            assert proof.current()
            return result, proof

        async def pending(done):
            try:
                late.append(await denied(read()))
            finally:
                done.set()

        async def fail():
            await started.wait()
            raise BranchFailure

        stream = SimpleNamespace(buffer=SimpleNamespace(readline=lambda _: replies.get(timeout=5)))
        with patch.object(sys, "stdin", stream), channel.player_scope("sayugs", "0" * 32, send, actor, adapter):
            parent_proof = _overseas_proof_intent()
            first, second = await asyncio.gather(nested(), nested())
            # Independent SQLite reads can finish in either order.
            assert sorted((first[0], second[0])) == [b"1", b"2"]
            assert parent_proof.current() and not first[1].current() and not second[1].current()
            assert await asyncio.shield(asyncio.gather(denied(read()))) == ["denied"]
            try:
                await asyncio.gather(pending(drained), pending(queued), fail())
            except BranchFailure:
                respond(requests[-1])
            else:
                raise AssertionError("sibling did not interrupt the join")
            await drained.wait()
            await queued.wait()
            assert late == ["denied", "denied"]
            assert await read() == b"4"
            assert [r["seq"] for r in requests] == [1, 2, 3, 4]

    async def normal():
        entered = []
        both = asyncio.Event()

        async def branch(role, value):
            entered.append(role)
            if len(entered) == 2:
                both.set()
            await both.wait()
            assert await lookup() == "local-fixture"
            assert await save(role, value) == value
            return value

        first = branch("alpha", 11)
        assert await asyncio.gather(first, branch("beta", 22), first) == [11, 22, 11]
        assert sorted(entered) == ["alpha", "beta"]
        assert await asyncio.gather(denied(save("wrong-owner", 1, owner="other")),
                                    denied(save("wrong-bot", 1, bot="other"))) == ["denied", "denied"]

        async def enclosing_join():
            return await asyncio.gather(save("nested-probe", 77))

        assert await asyncio.gather(enclosing_join()) == [[77]]

    async def no_admission():
        release = asyncio.Event()

        async def existing():
            await release.wait()
            return await denied(save("existing-task", 1))

        async def release_existing():
            release.set()
            assert await lookup() == "local-fixture"
            return "joined"

        existing_task = asyncio.create_task(existing())
        assert await asyncio.gather(existing_task, release_existing()) == ["denied", "joined"]

        detached_finished = asyncio.Event()

        async def detached():
            try:
                return await denied(save("never-awaited", 1))
            finally:
                detached_finished.set()

        unawaited = asyncio.gather(detached())
        await detached_finished.wait()
        await asyncio.sleep(0)  # Finish gather's normal done callback without joining it.
        assert unawaited.result() == ["denied"]

        async def joined():
            return await asyncio.create_task(denied(save("nested-unmanaged-task", 1)))

        assert await asyncio.gather(joined()) == ["denied"]
        assert await asyncio.gather(denied(TideRole.create(actor, adapter, "unapproved"))) == ["denied"]
        assert await asyncio.gather(denied(TideReading.check_depth(actor, adapter, "alpha", 11))) == ["denied"]
        assert await asyncio.gather(TideRole.check_nested(actor, adapter, "seed")) == ["denied"]
        assert await asyncio.shield(asyncio.gather(denied(save("shielded", 1)))) == ["denied"]

        async def raw_engine():
            async with engine.connect():
                pass

        assert await asyncio.gather(denied(raw_engine())) == ["denied"]

    async def matched_reads():
        nonlocal read_case

        def inspect_row():
            return TideReading.inspect_reading(actor, adapter, "alpha", 11)

        assert await asyncio.gather(inspect_row()) == [11]
        for read_case, direct_answer in [
            ("other-table", ["private-note"]),
            ("other-role", 22),
            ("extra-query", 22),
            ("caught-query", 11),
        ]:
            assert await inspect_row() == direct_answer
            assert await asyncio.gather(denied(inspect_row())) == ["denied"]
        read_case = "matched"

    async def no_owner():
        assert await asyncio.gather(denied(lookup()), denied(save("without-account", 1))) == ["denied", "denied"]

    async def on_error():
        entered = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()
        sibling_result = []
        failure = BranchFailure("first exception")

        async def sibling():
            assert await lookup() == "local-fixture"
            entered.set()
            await release.wait()
            try:
                sibling_result.append(await denied(lookup()))
                sibling_result.append(await denied(save("late-sibling", 1)))
            finally:
                finished.set()

        async def fail():
            await entered.wait()
            raise failure

        try:
            await asyncio.gather(sibling(), fail())
        except BranchFailure as exc:
            assert exc is failure
        else:
            raise AssertionError("gather swallowed the first exception")
        assert not finished.is_set()
        release.set()
        await finished.wait()
        assert sibling_result == ["denied", "denied"]

        async def fail_now():
            raise failure

        async def after_failure():
            await asyncio.sleep(0)
            return await save("collected", 33)

        values = await asyncio.gather(fail_now(), after_failure(), return_exceptions=True)
        assert values[0] is failure and values[1] == 33

    async def on_cancel():
        async def persist():
            try:
                await save("cancelled", 44)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                while task.cancelling():
                    task.uncancel()
                assert await denied(save("after-cancel", 1)) == "denied"
                raise

        await asyncio.gather(persist())

    async def cancel_future():
        from player_http import has_role_read_lease

        entered = asyncio.Event()
        checked = asyncio.Event()

        async def child():
            assert has_role_read_lease()
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                task = asyncio.current_task()
                while task.cancelling():
                    task.uncancel()
                assert not has_role_read_lease()
                assert await denied(lookup()) == "denied"
                assert await denied(save("cancelled-join", 1)) == "denied"
                checked.set()

        future = asyncio.gather(child())

        async def cancel_join():
            await entered.wait()
            assert future.cancel()

        canceller = asyncio.create_task(cancel_join())
        try:
            await future
        except asyncio.CancelledError:
            assert not asyncio.current_task().cancelling()
        else:
            raise AssertionError("gather failed to deliver its cancellation")
        await canceller
        assert checked.is_set()

    old_started = asyncio.Event()
    stopped = asyncio.Event()
    checked_stop = asyncio.Event()
    continue_old = asyncio.Event()

    async def stale():
        from player_http import has_role_read_lease

        async def suspended():
            assert await lookup() == "local-fixture"
            assert has_role_read_lease()
            old_started.set()
            await stopped.wait()
            assert not has_role_read_lease()
            assert await denied(lookup()) == "denied"
            assert await denied(save("stopped-before-replacement", 1)) == "denied"
            checked_stop.set()
            await continue_old.wait()
            assert not has_role_read_lease()
            return await denied(save("old-generation", 1))

        assert await asyncio.gather(suspended()) == ["denied"]
        assert await asyncio.gather(denied(save("new-join-old-delivery", 1))) == ["denied"]

    async def fresh():
        assert await asyncio.gather(save("new-generation", 55)) == [55]

    handlers = {
        "role_reads": role_reads,
        "normal": normal, "no_admission": no_admission, "matched_reads": matched_reads, "error": on_error,
        "cancel": on_cancel, "cancel_future": cancel_future, "stale": stale, "fresh": fresh, "no_owner": no_owner,
    }

    service = SV("record-task-contract")

    @service.on_prefix("record-task", prefix=False, block=True)
    async def run_case(bot, event):
        outcome = event.text.strip()
        await handlers[outcome]()
        return await bot.send(f"observed {outcome}")

    async def deliver(case):
        with binding_scope(actor, adapter, True, account_records=case != "no_owner"):
            from player_http import player_scope

            with player_scope("sayugs", "1" * 32, None, actor, adapter):
                return await dispatch(f"record-task {case}", actor_id=actor, adapter_id=adapter,
                                      conversation_kind="direct")

    async def sent(case):
        assert await deliver(case) == [{"text": f"observed {case}"}]

    for case in ("normal", "role_reads", "no_admission", "matched_reads", "error", "no_owner", "cancel_future"):
        await asyncio.wait_for(sent(case), timeout=12)
    expected = [
        ("alpha", 11, actor, adapter), ("beta", 22, actor, adapter),
        ("collected", 33, actor, adapter), ("nested-probe", 77, actor, adapter),
    ]
    assert rows(current_data) == expected

    waiting = asyncio.create_task(deliver("cancel"))
    await asyncio.wait_for(cancel_in_transaction.wait(), timeout=12)
    waiting.cancel()
    try:
        await asyncio.wait_for(waiting, timeout=12)
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("cancelled callback produced a normal result")
    assert rows(current_data) == expected

    old_delivery = asyncio.create_task(sent("stale"))
    await asyncio.wait_for(old_started.wait(), timeout=12)
    await runtime.stop()
    stopped.set()
    await asyncio.wait_for(checked_stop.wait(), timeout=12)
    assert rows(current_data) == expected
    replacement_data = folder / "replacement"
    replacement_data.mkdir()
    replacement = PluginRuntime(replacement_data)
    replacement.install(source, plugin)
    # The production replacement gets a new interpreter. Reuse only the empty
    # schema in this same-process probe so SQLModel's duplicated core class
    # registration does not recreate its existing indexes.
    (replacement_data / "orm").mkdir()
    copyfile(current_data / "orm/schema.sqlite3", replacement_data / "orm/schema.sqlite3")
    await migrate(replacement)
    try:
        continue_old.set()
        await asyncio.wait_for(old_delivery, timeout=12)
        assert rows(replacement_data) == []
        await asyncio.wait_for(sent("fresh"), timeout=12)
        assert rows(replacement_data) == [("new-generation", 55, actor, adapter)]
        assert rows(current_data) == expected
    finally:
        await replacement.stop()

    print("Managed gather preserved order, deduplication, ordinary sibling execution and output; owner rows stayed scoped across detach, failure, cancellation and generation replacement")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=Path, required=True)
    with TemporaryDirectory() as temp:
        asyncio.run(check(parser.parse_args().worker.resolve(), Path(temp).resolve()))
