"""Compare native SQL validation, wire values and a caller-owned SQLite channel."""

import asyncio
from contextlib import closing
import datetime
from decimal import Decimal
from pathlib import Path
import sqlite3
import sys
from unittest import TestCase
import uuid

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402

raises = TestCase().assertRaises


def probes(script="tests/contracts/storage/db_ports_contract.py"):
    return (
        ("runtime_bridge.db_rpc_host", script,
         "encode_sql_params decode_sql_params encode_sql_rows decode_sql_rows validate_rpc_sql validate_migration_sql"),
        ("runtime_bridge.db_rpc_worker", script,
         "set_db_rpc_write_context reset_db_rpc_write_context create_rpc_async_engine "
         "RpcAiosqliteConnection RpcAiosqliteConnection.cursor RpcAiosqliteConnection.commit "
         "RpcAiosqliteConnection.rollback RpcAiosqliteConnection.close RpcAiosqliteConnection.create_function "
         "RpcAiosqliteCursor RpcAiosqliteCursor.execute RpcAiosqliteCursor.executemany "
         "RpcAiosqliteCursor.fetchone RpcAiosqliteCursor.fetchmany RpcAiosqliteCursor.fetchall RpcAiosqliteCursor.close"),
    )


def codecs(host):
    row = (b"\x00\xff", datetime.datetime(2020, 1, 1), datetime.date(2020, 2, 1), datetime.time(9, 2),
           Decimal("4.60"), uuid.UUID(int=12), None, "样本")
    payload = host.encode_sql_params({"x": row, "b": bytearray(b"abc")})
    assert host.decode_sql_params(payload) == {"x": list(row), "b": b"abc"}
    rows = host.encode_sql_rows([row])
    assert host.decode_sql_rows(rows) == [row]
    assert host.decode_sql_rows('[0, ["值"]]') == [("值",)]
    with raises(ValueError):
        host.decode_sql_params('{"x":{"__gscore_date__":"invalid"}}')
    statements = [
        "CREATE TABLE IF NOT EXISTS item (id INTEGER)",
        "ALTER TABLE item ADD COLUMN label TEXT",
        "CREATE TABLE IF NOT EXISTS copy AS SELECT * FROM item",
        "SELECT 'ATTACH' /* comment */",
        "SELECT * FROM WebUser",
        "PRAGMA database_list",
        "CREATE TABLE IF NOT EXISTS x(id); SELECT 1",
    ]
    rpc = list(map(host.validate_rpc_sql, statements))
    ddl = list(map(host.validate_migration_sql, statements))
    assert list(map(bool, rpc)) == [False] * 4 + [True, True, False]
    assert list(map(bool, ddl)) == [False, False] + [True] * 5
    return dict(payload=payload, rows=rows, rpc=rpc, ddl=ddl)


class Channel:
    """In-process peer for this fixture only. Each comparison owns its own :memory: database."""

    def __init__(self, db):
        self.db = db
        self.frames = []
        self.keys = {}

    async def request(self, frame, *, timeout=None):
        from gscore_sdk.wire import rpc_frames as wire
        from gsuid_core.runtime_bridge import db_rpc_host as host

        readonly = isinstance(frame, wire.DbQueryRoReq)
        key = getattr(frame, "client_tx_key", "")
        self.frames.append([type(frame).__name__, getattr(frame, "sql", None), getattr(frame, "tx_id", 0),
                            getattr(frame, "commit", None), getattr(frame, "budget_s", None),
                            self.keys.setdefault(key, len(self.keys)), timeout])
        if isinstance(frame, wire.DbTxEndReq):
            (self.db.commit if frame.commit else self.db.rollback)()
            return wire.DbRpcResp(tx_id=frame.tx_id)
        assert readonly or isinstance(frame, wire.DbTxExecReq)
        assert host.validate_rpc_sql(frame.sql) is None
        if not readonly and not self.db.in_transaction:
            self.db.execute("BEGIN")
        tx = 0 if readonly else 1
        params = host.decode_sql_params(frame.params_json)
        self.db.set_authorizer(host._make_sqlite_authorizer(readonly=readonly))
        try:
            with closing(self.db.cursor()) as cur:
                (cur.executemany if frame.many else cur.execute)(frame.sql, params)
                return wire.DbRpcResp(tx_id=tx, columns=[c[0] for c in cur.description or ()],
                                      rows_json=host.encode_sql_rows(cur.fetchall()),
                                      rowcount=cur.rowcount, lastrowid=cur.lastrowid)
        except sqlite3.Error as exc:
            return wire.DbRpcResp(ok=False, tx_id=tx, error_type=type(exc).__name__, error_msg=str(exc))
        finally:
            self.db.set_authorizer(None)


async def client(api, channel):
    conn = await api.RpcAiosqliteConnection(channel)
    cur = await conn.cursor()
    await cur.execute("CREATE TABLE item (v INTEGER PRIMARY KEY)")
    await cur.executemany("INSERT INTO item VALUES (?)", [(1,), (2,), (3,)])
    assert cur.rowcount == 3 and conn.in_transaction
    await conn.commit()
    assert not conn.in_transaction
    await cur.execute("-- all\nSELECT v FROM item ORDER BY v")
    assert cur.description[0][0] == "v" and await cur.fetchone() == (1,)
    assert await cur.fetchmany() == [(2,)] and await cur.fetchall() == [(3,)]
    assert await cur.fetchone() is None
    await cur.execute("PRAGMA query_only=ON")
    with raises(sqlite3.OperationalError):
        await cur.execute("DELETE FROM item")
    await cur.execute("PRAGMA query_only=OFF")
    token = api.set_db_rpc_write_context(True, budget_s=4)
    try:
        await cur.execute("SELECT :v", {"v": b"\x00"})
        assert await cur.fetchone() == (b"\x00",) and conn.in_transaction
    finally:
        api.reset_db_rpc_write_context(token)
    with raises(sqlite3.IntegrityError):
        await cur.execute("INSERT INTO item VALUES (1)")
    await conn.rollback()
    await cur.execute("DELETE FROM item")
    await cur.close()
    await conn.close()
    assert not channel.db.in_transaction

    engine = api.create_rpc_async_engine(channel)
    try:
        async with engine.begin() as session:
            await session.exec_driver_sql("INSERT INTO item VALUES (?)", (4,))
        async with engine.connect() as session:
            total = (await session.exec_driver_sql("SELECT sum(v) FROM item")).scalar_one()
            assert total == 10
    finally:
        await engine.dispose()
    return dict(total=total, frames=channel.frames.copy())


async def isolation(api, host, channel):
    from plugin_bindings import binding_scope
    from port_errors import Unsupported

    assert not hasattr(api, "install_worker_core_db_rpc") and not hasattr(host, "HostDbRpcServer")
    with binding_scope("first", "adapter", True, writable=True):
        conn = api.RpcAiosqliteConnection(channel)
        engine = api.create_rpc_async_engine(channel)
        cur = await conn.cursor()
        await cur.execute("SELECT 7")
        saved = cur.fetchone
        frames = len(channel.frames)
        with raises(Unsupported):
            await asyncio.create_task(saved())
        with binding_scope("first", "adapter", True, writable=True):
            with raises(Unsupported):
                await saved()
        with binding_scope("second", "adapter", True, writable=True):
            with raises(Unsupported):
                await saved()
            with raises(Unsupported):
                await cur.execute("SELECT 8")
            with raises(Unsupported):
                api.RpcAiosqliteCursor(conn)
            with raises(Unsupported):
                await conn.commit()
            with raises(Unsupported):
                await engine.connect()
        assert frames == len(channel.frames) and await saved() == (7,)
        async with engine.connect() as session:
            assert (await session.exec_driver_sql("SELECT 3")).scalar_one() == 3
            await session.exec_driver_sql("DELETE FROM item")
        assert not channel.db.in_transaction
        await engine.dispose()
        await cur.execute("DELETE FROM item")
        frames = len(channel.frames)
        channel.closed = True
        with raises(sqlite3.InterfaceError):
            await cur.execute("SELECT 9")
        await conn.close()
        channel.closed = False
        await conn.commit()
        await conn.rollback()
        assert frames == len(channel.frames) and not conn.in_transaction
        channel.db.rollback()  # The peer owns cleanup after a transport failure.
        with raises(sqlite3.ProgrammingError):
            await cur.execute("SELECT 9")
    return api.RpcAiosqliteConnection(channel), api.create_rpc_async_engine(channel)


async def exercise(side, worker):
    sys.addaudithook(offline)
    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
    else:
        sys.path.insert(0, str(worker))
        from plugin_runtime import PluginRuntime
        from sayu_compat import install

        data = Path.cwd() / "data"
        install("fixture", "", data)
        runtime = PluginRuntime(data)
        runtime.install(Path.cwd(), "fixture")
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
        try:
            from gsuid_core.runtime_bridge import db_rpc_host as host, db_rpc_worker as api

            channel = Channel(db)
            result = dict(codecs=codecs(host), client=await client(api, channel))
            if side != "native":
                conn, engine = await isolation(api, host, channel)
                cur = await conn.cursor()
                await cur.execute("SELECT 1")
                ready, resume = asyncio.Event(), asyncio.Event()
                request = channel.request

                async def pending(*args, **kwargs):
                    response = await request(*args, **kwargs)
                    ready.set()
                    await resume.wait()
                    return response

                channel.request = pending
                task = asyncio.create_task(cur.execute("SELECT 2"))
                await asyncio.wait_for(ready.wait(), 2)
                frames = len(channel.frames)
        finally:
            if side != "native":
                await runtime.stop()
        if side != "native":
            from port_errors import Unsupported

            resume.set()
            with raises(Unsupported):
                await task
            with raises(Unsupported):
                await cur.fetchall()
            with raises(Unsupported):
                await conn.cursor()
            with raises(Unsupported):
                await engine.connect()
            with raises(Unsupported):
                host.encode_sql_params([])
            assert len(channel.frames) == frames
            await engine.dispose()
    return result


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
