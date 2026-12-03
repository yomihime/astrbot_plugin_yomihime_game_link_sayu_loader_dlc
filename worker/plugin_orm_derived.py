"""Validate the native parameterized field update against its issuing account."""

import sqlite3
import sys
from dataclasses import dataclass
from sqlalchemy import event, update
from sqlalchemy.dialects.sqlite import dialect
from plugin_orm_accounts import guard_owner_rows
from plugin_orm_cleanup import guard_references
from plugin_orm_preferences import guard_physical_table
from plugin_orm_receipts import ERROR, claim
from port_errors import Unsupported


def watch_enrollment(session, model, m, receipt):
    inserted = []

    @event.listens_for(session.sync_session, "pending_to_persistent")
    def newly_inserted(_, row):
        if type(row) is not model:
            return
        names = (m.user, m.adapter, m.role, m.partition[0], m.token, m.device, m.value)
        expected = (receipt.actor, receipt.adapter, receipt.role, m.partition[1], receipt.token, "", "")
        if tuple(getattr(row, k) for k in names) == expected and type(row.id) is int:
            inserted.append(row.id)

    # The caller publishes this identity only after the outer commit succeeds.
    return inserted


async def preserve_enrollment_keys(driver, table, mapping):
    # A native enrollment can repeat unchanged binding values. Changing a
    # credential before its later receipt check would erase its provenance.
    names = (mapping.role, mapping.partition[0], mapping.token, mapping.device, mapping.user, mapping.adapter, "id")
    changed = " OR ".join(f'OLD."{k}" COLLATE BINARY IS NOT NEW."{k}"' for k in names)
    async with driver.execute(
        f'CREATE TEMP TRIGGER _sayu_issued_keys BEFORE UPDATE ON main."{table}" '
        f"WHEN {changed} BEGIN SELECT RAISE(ABORT, 'account records require the matching private owner'); END"
    ):
        pass


@dataclass(frozen=True)
class FieldMapping:
    plugin: str
    model_module: str
    model: str
    table: str
    role: str
    partition: tuple[str, int]
    user: str
    adapter: str
    token: str
    device: str
    value: str

    def resolve(self, plugin, accounts, user_base, ambiguous):
        if plugin != self.plugin or self.table.casefold() in ambiguous:
            return None
        module = sys.modules.get(self.model_module)
        model = getattr(module, self.model, None)
        physical = accounts.get(model)
        if (not physical or physical[0] != self.table or model.__name__ != self.model
                or model.__module__ != self.model_module or model.__bases__ != (user_base,)):
            return None
        fields = physical[1]
        strings = {self.user, self.adapter, self.role, self.token, self.device, self.value}
        if (len(strings) != 6 or self.partition[0] in strings or type(self.partition[1]) is not int
                or fields.get(self.partition[0]) != "INTEGER"
                or any(fields.get(k) not in {"VARCHAR", "TEXT"} for k in strings)):
            return None
        return model


class DerivedWrite:
    def __init__(self, model, physical, mapping, filters, changes):
        self.receipt = claim(filters, changes, mapping)
        self.mapping = mapping
        self.enrolling = mapping.user in filters
        self.writes = frozenset(changes)
        self.reads = frozenset(filters)
        self.physical = physical
        statement = update(model)
        for key, value in filters.items():
            statement = statement.where(getattr(model, key) == value)
        compiled = statement.values(**changes).compile(dialect=dialect())
        self.sql = str(compiled)
        self.params = tuple(compiled.params[k] for k in compiled.positiontup)
        self.executed = False

    async def guard(self, driver):
        self.receipt.check()
        table, fields = self.physical
        m = self.mapping
        await guard_physical_table(driver, table, fields.keys(), column_types=fields)
        r = self.receipt
        await guard_owner_rows(driver, table, [(m.user, r.actor), (m.adapter, r.adapter)])
        await guard_references(driver, table)
        async with driver.execute("SELECT 1 FROM pragma_index_list(?) WHERE [unique] LIMIT 1", (table,)) as cur:
            if await cur.fetchone():
                raise Unsupported(ERROR)
        # Match the native column collation first, then require every target to
        # have the exact role and credential identity, even on legacy schemas.
        exact = " AND ".join(f'"{k}" COLLATE BINARY IS ?' for k in (m.role, m.user, m.adapter, m.token))
        device = f'"{m.device}" COLLATE BINARY IS ?'
        args = [r.role, r.actor, r.adapter, r.token, r.device]
        if self.enrolling and r.inserted_id is not None:
            device = f'({device} OR (id=? AND "{m.device}" COLLATE BINARY IS ? AND "{m.value}" COLLATE BINARY IS ?))'
            args.extend([r.inserted_id, "", ""])
        key, partition = m.partition
        async with driver.execute(
            f'SELECT count(*), count(CASE WHEN {exact} AND {device} THEN 1 END) '
            f'FROM main."{table}" WHERE "{m.role}"=? AND "{key}"=?',
            (*args, r.role, partition),
        ) as cur:
            total, matched = await cur.fetchone()
        if not total or total != matched:
            raise Unsupported(ERROR)

    def statement(self, sql, params, ctx, many):
        self.receipt.check()
        if self.executed or many or not ctx.isupdate or sql != self.sql or tuple(params) != self.params:
            raise Unsupported(ERROR)
        self.executed = True

    def permits(self, action, table, column, database, trigger):
        return (self.executed and not trigger and database == "main" and table == self.physical[0]
                and ((action == sqlite3.SQLITE_UPDATE and column in self.writes)
                     or (action == sqlite3.SQLITE_READ and column in self.reads)))

    def finish(self):
        self.receipt.check()
        if not self.executed:
            raise Unsupported(ERROR)
