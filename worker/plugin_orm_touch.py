"""Allow mapped account rows read in the private transaction to record their use."""

from collections import Counter
from dis import get_instructions
import sqlite3
import time

from sqlalchemy import bindparam, event, inspect, update
from sqlalchemy.dialects.sqlite import dialect
from sqlalchemy.sql.selectable import Select

from plugin_orm_accounts import guard_owner_rows
from plugin_orm_cleanup import guard_references
from plugin_orm_preferences import guard_physical_table
from port_errors import Unsupported


ERROR = "account usage timestamps require a loaded row of the current private owner"
TIMES = {"created_time", "last_used_time"}


def declarations(model, physical):
    if physical is None:
        return set()
    _, fields = physical
    if not ({"user_id", "bot_id", "last_used_time"} <= fields.keys()
            and all(fields[k] == "INTEGER" for k in TIMES & fields.keys())
            and all(fields[k] in {"VARCHAR", "TEXT"} for k in ("user_id", "bot_id"))):
        return set()
    result = set()
    for member in vars(model).values():
        if not isinstance(member, classmethod):
            continue
        function = getattr(member.__func__, "__wrapped__", None)
        if function is None or not hasattr(function, "__code__"):
            continue
        # This selects candidate methods only. Actual reads, mapped histories
        # and every parameterized driver UPDATE are checked independently.
        writes = {op.argval for op in get_instructions(function) if op.opname == "STORE_ATTR"}
        if writes and writes <= TIMES & fields.keys():
            result.add(function)
    return result


def mapped_select(statement, model):
    return (isinstance(statement, Select) and len(statement.column_descriptions) == 1
            and statement.column_descriptions[0].get("expr") is model)


class AccountTouch:
    def __init__(self, model, physical, owner):
        self.model = model
        self.physical = physical
        self.actor = owner.actor
        self.adapter = owner.adapter
        self.started = int(time.time())
        self.rows = {}
        self.expected = Counter()
        self.flushing = False
        self.reading = False
        self.seen_select = False

    async def guard(self, driver):
        table, fields = self.physical
        await guard_physical_table(driver, table, fields.keys(), column_types=fields)
        await guard_owner_rows(driver, table, [("user_id", self.actor), ("bot_id", self.adapter)])
        await guard_references(driver, table)
        # A UNIQUE constraint with ON CONFLICT REPLACE can remove an unrelated
        # row as a side effect. Limit this port to ordinary timestamp updates.
        async with driver.execute('SELECT 1 FROM pragma_index_list(?) WHERE [unique] LIMIT 1', (table,)) as cur:
            if await cur.fetchone():
                raise Unsupported(ERROR)

    def permits(self, action, table, column, database, trigger):
        if trigger or database != "main" or table != self.physical[0]:
            return False
        if action == sqlite3.SQLITE_READ:
            return (self.reading and self.seen_select and column in self.physical[1]) or (
                self.flushing and column == "id"
            )
        return self.flushing and action == sqlite3.SQLITE_UPDATE and column in TIMES

    def statement(self, sql, params, ctx, many):
        if ctx.isupdate and self.flushing:
            for args in params if many else [params]:
                entry = (sql, tuple(args))
                if self.expected[entry] <= 0:
                    raise Unsupported(ERROR)
                self.expected[entry] -= 1
        elif (self.reading and not self.seen_select and ctx.compiled and not many
              and mapped_select(ctx.compiled.statement, self.model)):
            self.seen_select = True
        else:
            raise Unsupported(ERROR)

    def session(self, real):
        touch = self

        @event.listens_for(real.sync_session, "loaded_as_persistent")
        def loaded(session, row):
            if (not touch.reading or not touch.seen_select or type(row) is not touch.model
                    or (row.user_id, row.bot_id) != (touch.actor, touch.adapter)):
                raise Unsupported(ERROR)
            touch.rows[row.id] = (row, {k: getattr(row, k) for k in TIMES & touch.physical[1].keys()})

        class UsageSession:
            async def execute(self, statement):
                if touch.reading or not mapped_select(statement, touch.model):
                    raise Unsupported(ERROR)
                touch.reading = True
                touch.seen_select = False
                try:
                    # The plugin chooses its own predicates, ordering, and how
                    # to consume the SQLAlchemy result. Suppress implicit UOW
                    # writes until the host has validated the pending changes.
                    with real.no_autoflush:
                        return await real.execute(statement)
                finally:
                    touch.reading = False

        return UsageSession()

    async def flush(self, session):
        if session.new or session.deleted:
            raise Unsupported(ERROR)
        table = self.model.__table__
        finished = int(time.time())
        for row in session.dirty:
            state = inspect(row)
            if (type(row) is not self.model or not state.persistent or state.identity != (row.id,)
                    or row.id not in self.rows or self.rows[row.id][0] is not row
                    or (row.user_id, row.bot_id) != (self.actor, self.adapter)):
                raise Unsupported(ERROR)
            prior = self.rows[row.id][1]
            changed = {c.name for c in table.c if state.attrs[c.name].history.has_changes()}
            if not changed <= prior.keys() or ("created_time" in changed and prior["created_time"] is not None):
                raise Unsupported(ERROR)
            if not changed:
                continue
            stamps = {getattr(row, k) for k in changed if type(getattr(row, k)) is int}
            if (len(stamps) != 1 or any(type(getattr(row, k)) is not int for k in changed)
                    or not self.started <= next(iter(stamps)) <= finished):
                raise Unsupported(ERROR)
            sql = update(table).where(table.c.id == bindparam("_pk")).values(
                {k: bindparam(k) for k in changed}
            ).compile(dialect=dialect())
            args = tuple(row.id if k == "_pk" else getattr(row, k) for k in sql.positiontup)
            self.expected[(str(sql), args)] += 1
        self.flushing = True
        try:
            await session.flush()
            if any(self.expected.values()):
                raise Unsupported(ERROR)
        finally:
            self.flushing = False
