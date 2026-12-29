"""Episode FTS5 shares its owner's SQLite transaction, never a process-wide index."""

from contextlib import contextmanager
from contextvars import ContextVar
import sqlite3

from plugin_ai.identity import identity_session
from plugin_ai.store import owner
from plugin_ai.timeline import require_scope, require_scopes
from port_errors import Unsupported


_bound = ContextVar("episode_index", default=None)
_TABLE = "aimemepisode_fts"
_SHADOWS = frozenset(_TABLE + "_" + part for part in ("data", "idx", "config", "content", "docsize"))
_DML = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_UPDATE}


def prepare_index(db, access):
    # The first authorized write already holds the private migration lock.
    # Readers of an empty template or a legacy file use the native LIKE fallback.
    try:
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS aimemepisode_fts USING "
                   "fts5(episode_id UNINDEXED, scope_key UNINDEXED, content, tokenize='unicode61')")
    except sqlite3.OperationalError as exc:
        if "no such module: fts5" not in str(exc):
            raise
        access.root.episode_fts_unavailable = True


class _Index:
    def __init__(self, session, access):
        self.session = session
        self.access = access
        self.pending = None
        self.running = self.dirty = self.committing = False

    def permits(self, action, table, column, database, trigger):
        # On SQLite's driver thread. The normal authorizer has already checked
        # access.live(). FTS5 writes deferred segments *during* SQLite COMMIT.
        if database != "main" or trigger or not (self.running or self.committing):
            return False
        if action == sqlite3.SQLITE_PRAGMA:
            return table == "data_version" and column is None
        if self.committing:
            if action == sqlite3.SQLITE_READ and table == "aimemepisode_fts_config":
                return True
            return (self.access.writable and table in {"aimemepisode_fts_data", "aimemepisode_fts_idx"}
                    and (action in _DML or action == sqlite3.SQLITE_READ))
        return (table == _TABLE or table in _SHADOWS) and (
            action == sqlite3.SQLITE_READ or self.access.writable and action in _DML
        )

    def statement(self, conn, cursor, statement, parameters, context, executemany):
        # A literal COMMIT submitted through execute() is not a commit hook.
        self.committing = False
        self.running = self.pending is not None and statement is self.pending
        self.pending = None

    def commit(self, conn):
        self.committing = self.dirty

    def reset(self, session, transaction):
        self.committing = False
        if transaction.parent is None:
            self.dirty = False

    async def execute(self, operation, params):
        # Never expose an execute(sql) grant. The only variable SQL is a
        # bounded count of placeholders. Run directly on this session's
        # connection, with autoflush and user-supplied objects out of scope.
        write = operation != "match"
        _check(self.session, write=write)
        if operation == "match":
            require_scopes(params[:-2])
            marks = ",".join("?" for _ in params[:-2])
            sql = (f"SELECT episode_id FROM aimemepisode_fts WHERE scope_key IN ({marks}) "
                   "AND aimemepisode_fts MATCH ? ORDER BY bm25(aimemepisode_fts) LIMIT ?")
        elif operation == "remove":
            marks = ",".join("?" for _ in params)
            sql = f"DELETE FROM aimemepisode_fts WHERE episode_id IN ({marks})"
        elif operation == "remove_scope":
            from plugin_ai.bulk import exact

            scope, = exact(params, write=True)
            params = (scope,)
            sql = "DELETE FROM aimemepisode_fts WHERE scope_key = ?"
        elif operation == "add":
            require_scopes({scope for _, scope, _ in params})
            sql = "INSERT INTO aimemepisode_fts(episode_id,scope_key,content) VALUES (?,?,?)"
        else:
            raise Unsupported("unknown episode index operation")
        conn = await self.session.connection()
        self.access.check()
        self.pending = sql
        try:
            result = await conn.exec_driver_sql(sql, params)
            self.dirty |= write
            return result
        finally:
            self.pending = None
            self.running = False


@contextmanager
def bind_index(session, access):
    from sqlalchemy import event

    index = _Index(session, access)
    token = _bound.set(index)
    access.episode_index = index
    event.listen(session.bind.sync_engine, "before_cursor_execute", index.statement)
    event.listen(session.bind.sync_engine, "commit", index.commit)
    event.listen(session.sync_session, "after_transaction_end", index.reset)
    try:
        yield
    finally:
        access.episode_index = None
        _bound.reset(token)
        event.remove(session.bind.sync_engine, "before_cursor_execute", index.statement)
        event.remove(session.bind.sync_engine, "commit", index.commit)
        event.remove(session.sync_session, "after_transaction_end", index.reset)


def _check(session, *, write):
    index = _bound.get()
    if (not index or index.session is not session or index.access.episode_index is not index
            or index.access.origin is not owner(write=write) or write and not index.access.writable):
        raise Unsupported("episode index requires the current private identity session")
    index.access.check()
    return index


def ensure(session):
    # No DDL or global readiness flag in an arbitrary caller-supplied session.
    index = _check(session, write=True)
    return not getattr(index.access.root, "episode_fts_unavailable", False)


async def _rows(session, ids, scopes=None):
    from gsuid_core.ai_core.memory.database.models import AIMemEpisode as Episode
    from sqlmodel import col, select

    if any(type(eid) is not str for eid in ids):
        raise Unsupported("episode index requires string IDs")
    await session.flush()
    rows = {}
    for i in range(0, len(ids), 400):
        # Deletion needs only scope metadata. For a detached index request
        # never fetch the text of rows outside the validated scopes.
        stmt = select(Episode.id, Episode.scope_key)
        if scopes is not None:
            stmt = stmt.add_columns(Episode.content).where(col(Episode.scope_key).in_(scopes))
        stmt = stmt.where(col(Episode.id).in_(ids[i:i + 400]))
        for eid, scope, *body in await session.execute(stmt):
            require_scope(scope)
            rows[eid] = (scope, body[0] if body else None)
    return rows


async def index_episodes(session, episodes, *, replace):
    from gsuid_core.ai_core.memory.database.models import AIMemEpisode
    from gsuid_core.ai_core.memory.database.fts import _index_text

    if not ensure(session) or not episodes:
        return
    episodes = tuple(episodes)
    values = [(ep.id, ep.scope_key, ep.content) for ep in episodes]
    scopes = {scope for _, scope, _ in values}
    require_scopes(scopes)
    ids = [eid for eid, _, _ in values]
    pending = session.new
    if all(type(ep) is AIMemEpisode and ep in pending for ep in episodes):
        # The common create/bulk path already has the exact rows. Flush in
        # the same transaction instead of reading the entire batch back.
        await session.flush()
    else:
        rows = await _rows(session, ids, scopes)
        if any(rows.get(eid) != (scope, content) for eid, scope, content in values):
            raise Unsupported("episode does not match a private memory row")
    index = _check(session, write=True)
    if replace:
        await index.execute("remove", tuple(ids))
    for i in range(0, len(values), 100):
        await index.execute("add", [(eid, scope, _index_text(text)) for eid, scope, text in values[i:i + 100]])


async def delete_episode_ids(session, ids):
    if not ensure(session) or not ids:
        return
    owned = tuple(await _rows(session, list(ids)))
    for i in range(0, len(owned), 400):
        await _check(session, write=True).execute("remove", owned[i:i + 400])


async def match(keys, query, limit):
    async with identity_session() as session:
        result = await _check(session, write=False).execute("match", (*keys, query, limit))
        return [str(row[0]) for row in result if row[0]]


def check_query(user_id, scope, bot_id=""):
    current = owner()
    if user_id != current.actor or bot_id and bot_id != current.adapter:
        raise Unsupported("lexical query belongs to another owner")
    require_scope(scope)


def check_seeds(episodes):
    owner()
    for ep in episodes:
        if ep.get("scope_key"):
            require_scope(ep["scope_key"])
