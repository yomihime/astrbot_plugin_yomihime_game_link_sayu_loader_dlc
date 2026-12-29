"""Allow one native unit-of-work write after its exact mapped owner/role lookup."""

from dataclasses import dataclass
from inspect import signature
from itertools import permutations
import sqlite3
from types import SimpleNamespace

from sqlalchemy import and_, bindparam, event, inspect, insert, select, update
from sqlalchemy.dialects.sqlite import dialect
from sqlalchemy.sql.selectable import Select

from plugin_orm_accounts import guard_account, guard_owner_rows, permits_account
from plugin_orm_cleanup import (
    KEYS,
    guard_references,
    guard_role_comparison,
    owned_columns,
)
from plugin_record_tasks import RecordOwner
from port_errors import Unsupported


ERROR = "record writes require the selected private owner, role and mapped inputs"


def declarations(model, base):
    physical = owned_columns(model, base)
    if not physical:
        return {}
    methods = {}
    for member in vars(model).values():
        if not isinstance(member, classmethod):
            continue
        function = getattr(member.__func__, "__wrapped__", None)
        if function is None or not hasattr(function, "__code__"):
            continue
        names = set(tuple(signature(function).parameters)[2:])
        # Accept only a decorated model method with actual field inputs. This
        # declaration alone grants no SQL read or write.
        if set(KEYS) < names <= physical[1].keys() - {"id"}:
            methods[function] = names
    if not methods:
        return {}
    sql = {}
    for order in permutations(KEYS):
        clause = and_(*(model.__table__.c[k] == bindparam(k) for k in order))
        sql[str(select(model).where(clause).compile(dialect=dialect()))] = order
    return {f: (physical, names, sql) for f, names in methods.items()}


@dataclass
class RecordWrite:
    model: type
    values: dict
    statements: dict
    scope: object
    authorizer: object = None
    selected: bool = False
    disabled: bool = False
    flushing: bool = False
    first: object = None
    expected: tuple | None = None
    emitted: bool = False
    active_statement: bool = False
    rejected: bool = False

    @property
    def borrowed(self):
        return isinstance(self.scope.origin, RecordOwner)

    @classmethod
    def bind(cls, model, declaration, values, owner):
        if not declaration or not values:
            return None
        physical, names, statements = declaration
        if not names <= values.keys() or any(
            type(values[k]) not in (str, int, bool, float, type(None)) for k in names
        ):
            return None
        if (values["user_id"], values["bot_id"]) != (owner.actor, owner.adapter):
            return None
        if type(values["uid"]) is not str or not values["uid"]:
            return None
        scope = SimpleNamespace(
            account=physical, origin=owner, role=values["uid"], writable=True
        )
        return cls(model, {k: values[k] for k in names}, statements, scope)

    def observe(self, session):
        @event.listens_for(session.sync_session, "loaded_as_persistent")
        def loaded(session, instance):
            if self.selected and type(instance) is self.model and self.first is None:
                self.first = instance

        if self.borrowed:
            # The SQLite authorizer is open only while this verified cursor
            # executes, including reads needed by the guarded ORM flush.
            engine = session.sync_session.bind

            @event.listens_for(engine, "after_cursor_execute")
            def finished(conn, cursor, statement, parameters, context, executemany):
                self.active_statement = False

            @event.listens_for(engine, "handle_error")
            def failed(context):
                self.active_statement = False
                self.rejected = True

    def statement(self, conn, sql, params, context, many):
        if self.flushing:
            if self.emitted or many or self.expected != (sql, params):
                raise Unsupported(ERROR)
            self.emitted = True
            self.active_statement = True
            return
        if self.disabled:
            if self.borrowed:
                self.rejected = True
                raise Unsupported(ERROR)
            return
        order = self.statements.get(sql)
        compiled = context.compiled
        if (
            self.selected
            or not order
            or many
            or not compiled
            or not isinstance(compiled.statement, Select)
            or len(compiled.statement.column_descriptions) != 1
            or compiled.statement.column_descriptions[0].get("expr") is not self.model
            or params != tuple(self.values[key] for key in order)
        ):
            self.disabled = True
            if self.borrowed:
                self.rejected = True
                raise Unsupported(ERROR)
            return

        async def start_snapshot(driver):
            async with driver.execute("BEGIN"):
                pass
            table = self.scope.account[0]
            keys = [(k, self.values[k]) for k in ("user_id", "bot_id")]
            await guard_owner_rows(driver, table, keys)
            await guard_role_comparison(driver, table, self.scope.role)

        self.disabled = True
        self.active_statement = True
        try:
            conn.connection.dbapi_connection.run_async(start_snapshot)
        except BaseException:
            self.active_statement = False
            self.rejected = True
            raise
        self.disabled = False
        self.selected = True

    async def guard(self, session):
        async def validate(driver):
            await driver.set_authorizer(None)
            try:
                table = self.scope.account[0]
                await guard_account(driver, self.scope, indexed=False)
                await guard_references(driver, table)
                columns = self.model.__table__.c
                async with driver.execute(f'PRAGMA main.table_xinfo("{table}")') as cur:
                    if any(
                        bool(r[3]) != (not columns[r[1]].nullable) or r[4] is not None
                        for r in await cur.fetchall()
                    ):
                        raise Unsupported(ERROR)
                if self.first is None:
                    async with driver.execute(
                        f'SELECT 1 FROM main."{table}" WHERE uid = ? LIMIT 1',
                        (self.scope.role,),
                    ) as cur:
                        if await cur.fetchone():
                            raise Unsupported(ERROR)
            finally:
                await driver.set_authorizer(self.authorizer)

        conn = await session.connection()
        await conn.run_sync(lambda c: c.connection.dbapi_connection.run_async(validate))

    def permits(self, action, table, column, database, trigger):
        if self.borrowed:
            if not self.active_statement:
                self.rejected = True
                return False
            if action == sqlite3.SQLITE_READ and not self.flushing:
                name, fields = self.scope.account
                return (
                    database == "main"
                    and table == name
                    and column in fields
                    and not trigger
                )
        if action == sqlite3.SQLITE_DELETE:
            return False
        if action == sqlite3.SQLITE_UPDATE and column not in self.values.keys() - set(
            KEYS
        ):
            return False
        return self.flushing and permits_account(
            self.scope, action, table, column, database, trigger
        )

    async def flush(self, session):
        if self.borrowed and self.rejected:
            raise Unsupported(ERROR)
        rows = list(session.new) + list(session.dirty)
        if not rows and not session.deleted:
            return
        if self.disabled or not self.selected or len(rows) != 1 or session.deleted:
            raise Unsupported(ERROR)
        row = rows[0]
        if type(row) is not self.model or any(
            getattr(row, k) != self.values[k] for k in KEYS
        ):
            raise Unsupported(ERROR)
        state = inspect(row)
        if self.first is None:
            if not state.pending or row.id is not None:
                raise Unsupported(ERROR)
        elif (
            row is not self.first or not state.persistent or state.identity != (row.id,)
        ):
            raise Unsupported(ERROR)
        table = self.model.__table__
        values = {}
        for col in table.c:
            name = col.name
            if name == "id":
                continue
            if (
                col.onupdate is not None
                or col.server_default is not None
                or col.server_onupdate is not None
            ):
                raise Unsupported(ERROR)
            if self.first is not None and not state.attrs[name].history.has_changes():
                continue
            if name in self.values:
                expected = self.values[name]
            elif self.first is None:
                if col.default is not None and not col.default.is_scalar:
                    raise Unsupported(ERROR)
                expected = col.default.arg if col.default is not None else None
            else:
                raise Unsupported(ERROR)
            actual = getattr(row, name)
            if type(actual) is not type(expected) or actual != expected:
                raise Unsupported(ERROR)
            values[name] = int(actual) if type(actual) is bool else actual
        # Pin the actual driver statement and positional values too. Mapper
        # hooks and implicit flushes cannot introduce another DML operation.
        if values:
            bindings = {k: bindparam(k) for k in values}
            if self.first is None:
                statement = insert(table).values(bindings)
            else:
                statement = (
                    update(table)
                    .where(table.c.id == bindparam("_record_id"))
                    .values(bindings)
                )
                values["_record_id"] = state.identity[0]
            compiled = statement.compile(dialect=dialect())
            self.expected = (
                str(compiled),
                tuple(values[k] for k in compiled.positiontup),
            )
        await self.guard(session)
        self.flushing = True
        try:
            await session.flush()
            if self.expected is not None and not self.emitted:
                raise Unsupported(ERROR)
        finally:
            self.flushing = False
