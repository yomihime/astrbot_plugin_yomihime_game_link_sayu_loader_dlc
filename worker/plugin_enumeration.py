"""Profile-scoped, read-only enumeration of an explicitly supplied account inventory."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
import json
import sqlite3

import plugin_bindings
from port_errors import MissingPort


class EnumerationUnavailable(MissingPort):
    """The current delivery cannot enumerate this profile's raw account records."""


_current = ContextVar("account_enumeration", default=None)
_installed = None


@dataclass
class _Lease:
    authority: object
    owner: plugin_bindings.Owner
    active: bool = True
    snapshot: dict | None = None
    source: "_Lease | None" = None

    def live(self):
        return (
            self.active and self.owner.active and self.owner.task is not None
            and not self.owner.task.cancelling()
            and (self.source is None or self.source.live())
        )


@contextmanager
def callback_inventory(parent, child):
    """Give each dispatched callback its own snapshot under the issuing grant."""
    source = _current.get()
    if source is None:
        yield
        return
    # A refresh may already have narrowed a grant to a checked set of rows.
    # Nested dispatch must never reopen that grant with a broader view.
    delegated = None
    if (source.owner is parent and child is not None and source.snapshot is None
            and source.authority.valid(source)):
        delegated = _Lease(source.authority, child, source=source)
    token = _current.set(delegated)
    try:
        yield
    finally:
        if delegated is not None:
            delegated.active = False
        _current.reset(token)


@contextmanager
def owner_inventory(bot_id):
    """Validate the whole batch before the first exchange, without lending another user's grant."""
    lease = _current.get()
    if lease is None:
        raise EnumerationUnavailable("profile refresh requires an administrator inventory lease")
    authority = lease.authority
    authority.require_delivery()
    owner = lease.owner
    if not owner.account_records or owner.adapter != bot_id or lease.snapshot is not None:
        raise EnumerationUnavailable("profile refresh outside the current private account")
    snapshot = {}
    for table in ("bindings", "users"):
        rows = tuple(dict(row) for row in authority._read_rows(table))
        if any((row.get("bot_id"), row.get("user_id")) != (bot_id, owner.actor) for row in rows):
            raise EnumerationUnavailable("cross-owner refresh requires independent account grants")
        snapshot[table] = rows
    lease.snapshot = snapshot
    try:
        yield
    finally:
        lease.snapshot = None


class ProfileInventory:
    def __init__(self, admins, read_rows, *, user_model=None):
        self._admins = frozenset(admins)
        self._read_rows = read_rows
        self._user_model = user_model
        self._generation = object()

    def retire(self):
        global _installed
        if _installed is self._generation:
            _installed = None

    def _owner(self):
        from plugin_mys import _owns_task

        owner = plugin_bindings._current.get()
        if (
            self._generation is not _installed
            or self._read_rows is None
            or not owner
            or not owner.active
            or not owner.writable
            or not _owns_task(owner)
            or (owner.actor, owner.adapter) not in self._admins
        ):
            raise EnumerationUnavailable(
                "profile account inventory requires an authorized private administrator delivery"
            )
        return owner

    @contextmanager
    def delivery(self):
        """Enter from the trusted adapter only after authorizing the current delivery."""
        lease = _Lease(self, self._owner())
        token = _current.set(lease)
        try:
            yield
        finally:
            lease.active = False
            _current.reset(token)

    def valid(self, lease):
        return (
            lease is not None and _current.get() is lease and lease.live()
            and lease.authority is self and self._generation is _installed
        )

    def require_delivery(self):
        owner = self._owner()
        lease = _current.get()
        if not self.valid(lease) or lease.owner is not owner:
            raise EnumerationUnavailable(
                "no active administrator grant for this profile"
            )
        return lease

    def _authorized_records(self, table):
        from plugin_status_inventory import active_snapshot

        lease = _current.get()
        if lease is not None and lease.snapshot is not None:
            return self.require_delivery().snapshot[table]
        view = active_snapshot()
        if view is not None:
            return view.records(self, table)
        self.require_delivery()
        return self._read_rows(table)

    def rows(self, table, model):
        result = []
        for values in self._authorized_records(table):
            if issubclass(model, plugin_bindings.GsBind):
                row = model._from_storage(deepcopy(values))
            elif hasattr(model, "__table__"):
                row = model(**deepcopy(values))
                if table == "users" and model is self._user_model:
                    from sqlalchemy import inspect
                    from sqlalchemy.orm import make_transient_to_detached

                    state = inspect(row, raiseerr=False)
                    if state is not None and state.transient and all(
                        values.get(column.key) is not None and state.dict.get(column.key) is not None
                        for column in state.mapper.primary_key
                    ):
                        # A loaded SQLModel row has no caller-supplied fields.
                        # Never give a partial or unregistered object an ORM identity.
                        if hasattr(row, "model_fields_set"):
                            row.model_fields_set.clear()
                        make_transient_to_detached(row)
            else:
                row = model()
                vars(row).update(deepcopy(values))
            result.append(row)
        return result


def install_enumeration(models, *, admins=(), read_rows=None):
    """Install ordinary model methods. Only the caller receives the grant issuer.

    A trusted inventory provider returns complete row mappings from the bound
    profile. Without a provider and an administrator allowlist no rows can be read.
    """
    global _installed
    authority = ProfileInventory(admins, read_rows, user_model=models.GsUser)
    binding_model = models.GsBind

    class BindingQueries:
        @classmethod
        async def get_all_data(cls):
            return authority.rows("bindings", cls)

        @classmethod
        async def get_distinct_list(cls, column):
            from sqlalchemy import create_engine, select
            from sqlalchemy.orm import Session

            if cls is not binding_model or not hasattr(cls, "__table__"):
                raise EnumerationUnavailable("distinct bindings require the registered binding model")
            table = binding_model.__table__
            if not any(column is getattr(cls, field.key) for field in table.columns):
                raise EnumerationUnavailable("expected a mapped column of the binding inventory")
            rows = [dict(values) for values in authority._authorized_records("bindings")]
            # Keep SQLite's DISTINCT and SQLAlchemy's Row mapping (including lookup
            # by InstrumentedAttribute). Only the granted binding snapshot is input.
            engine = create_engine("sqlite://")
            try:
                with Session(engine) as session:
                    table.create(session.connection())
                    if rows:
                        session.execute(table.insert(), rows)
                    return session.execute(select(column).distinct()).all()
            finally:
                engine.dispose()

        @classmethod
        async def get_group_all_uid(cls, group_id):
            rows = authority.rows("bindings", cls)
            # Native uses SQLite LIKE without escaping SQL wildcards and returns
            # the first matching binding object, including its other game columns.
            from sqlalchemy import bindparam, func, select
            from sqlalchemy.dialects.sqlite import dialect

            groups = func.json_each(bindparam("groups")).table_valued("key", "value")
            query = select(groups.c.key).where(groups.c.value.contains(group_id)).limit(1)
            statement = query.compile(dialect=dialect(paramstyle="named"))
            with closing(sqlite3.connect(":memory:")) as db:
                params = {**statement.params, "groups": json.dumps([r.group_id for r in rows])}
                match = db.execute(str(statement), params).fetchone()
            return rows[match[0]] if match is not None else None

        @classmethod
        async def get_all_uid_list_by_game(cls, bot_id, game_name=None):
            rows = await cls.get_all_data()
            result = []
            for row in rows:
                if row.bot_id == bot_id:
                    value = getattr(row, cls.get_gameid_name(game_name))
                    if value:
                        result.extend(value.split("_"))
            return result

    class InventoryQueries:
        @classmethod
        async def get_all_data(cls):
            return authority.rows("users", cls)

        @classmethod
        async def get_all_user(cls, without_error=True):
            return [
                row
                for row in await cls.get_all_data()
                if row.cookie and (not without_error or row.status is None)
            ]

        @classmethod
        async def get_all_cookie(cls):
            return [row.cookie for row in await cls.get_all_user()]

        @classmethod
        async def get_all_stoken(cls):
            return [row.stoken for row in await cls.get_all_user() if row.stoken]

        @classmethod
        async def get_all_error_cookie(cls):
            # The pinned core first filters to valid users, then checks status.
            return [row.cookie for row in await cls.get_all_user() if row.status]

        @classmethod
        async def get_all_push_user_list(cls):
            return await cls.get_push_user_list()

        @classmethod
        async def get_all_sign_user_list(cls):
            return await cls.get_sign_user_list()

        @classmethod
        async def get_push_user_list(cls, push_title=None):
            column = (
                "push_switch" if push_title is None else f"{push_title}_push_switch"
            )
            return [
                row for row in await cls.get_all_user() if getattr(row, column) != "off"
            ]

        @classmethod
        async def get_sign_user_list(cls, sign_title=None):
            column = (
                "sign_switch" if sign_title is None else f"{sign_title}_sign_switch"
            )
            return [
                row for row in await cls.get_all_user() if getattr(row, column) != "off"
            ]

    # SQLAlchemy must keep the original mapped class for row hydration and column
    # expressions. Only replace its profile-wide queries with the admin port.
    for name, queries in (("GsBind", BindingQueries), ("GsUser", InventoryQueries)):
        model = getattr(models, name)
        if hasattr(model, "__table__"):
            for method_name, method in vars(queries).items():
                if isinstance(method, classmethod):
                    setattr(model, method_name, method)
        else:
            setattr(models, name, type(name, (queries, model), {}))
    _installed = authority._generation
    return authority
