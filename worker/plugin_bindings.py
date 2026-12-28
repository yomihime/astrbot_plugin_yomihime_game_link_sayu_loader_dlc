"""Owner-scoped UID bindings in the profile's private SQLite database."""

from contextlib import closing, contextmanager
import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
import re
import sqlite3
from typing import ClassVar
from weakref import WeakKeyDictionary

from port_errors import MissingPort


@dataclass
class Owner:
    actor: str
    adapter: str
    writable: bool
    active: bool = True
    private: bool = False
    task: asyncio.Task | None = None
    preferences: bool = False
    plugin_data: bool = False
    uid_read: bool = True
    uid_write: bool = False
    account_records: bool = False
    mcp_credentials: bool = False
    record_generation: object = None
    subscription_event: tuple[str, str] | None = None
    subscription_target: object | None = None


_stores = WeakKeyDictionary()
_current = ContextVar("binding_owner", default=None)
_COLUMNS = ("uid", "sr_uid", "bb_uid", "bbb_uid", "zzz_uid", "wd_uid", "pp_uid")
_ACCOUNT_COLUMNS = (*_COLUMNS, "mys_id")
_FIELDS = (*_ACCOUNT_COLUMNS, "group_id")


@contextmanager
def binding_scope(
    actor,
    adapter,
    private,
    *,
    writable=False,
    preferences=False,
    plugin_data=False,
    uid_read=True,
    uid_write=False,
    account_records=False,
    mcp_credentials=False,
    subscription_event=None,
    subscription_target=None,
):
    owner = Owner(
        actor,
        adapter,
        writable,
        bool(private and actor and adapter),
        private=bool(private),
        preferences=preferences,
        plugin_data=plugin_data,
        uid_read=uid_read,
        uid_write=uid_write,
        account_records=account_records,
        mcp_credentials=mcp_credentials,
        subscription_event=subscription_event,
        subscription_target=subscription_target,
    )
    if owner.active and account_records and not writable:
        from plugin_record_tasks import current_generation

        owner.record_generation = current_generation()
    try:
        owner.task = asyncio.current_task()
    except RuntimeError:
        pass  # Synchronous entry has no owning event-loop task.
    token = _current.set(owner)
    try:
        yield
    finally:
        owner.active = False
        _current.reset(token)


async def get_uid(
    bot, ev, bind_model, game_name=None, get_user_id=False, pattern=r"\d+"
):
    matches = re.findall(pattern, ev.text) if pattern else []
    actor = ev.at or ev.user_id
    uid = (
        matches[0]
        if matches
        else await bind_model.get_uid_by_game(actor, ev.bot_id, game_name)
    )
    return (uid, actor) if get_user_id else uid


def _binding_path(model):
    # An alias or subclass retained across reload must never borrow a new
    # invocation's permissions to reopen the previous generation's database.
    for base in model.__mro__:
        if base in _stores:
            path, check_active = _stores[base]
            check_active()
            return path
    return model.path


@contextmanager
def _transaction(model, user_id, bot_id, *, write=False, uid_write=False, account=False):
    owner = _current.get()
    if (
        not owner
        or not owner.active
        or owner.task is None
        or owner.task is not asyncio.current_task()
        or not owner.uid_read
        or user_id != owner.actor
        or bot_id != owner.adapter
    ):
        raise MissingPort("bindings require the current owner delivery")
    if account and not owner.account_records:
        raise MissingPort("account fields require the current private account delivery")
    if write and not (owner.writable or (uid_write and owner.uid_write) or account):
        raise MissingPort(
            "binding mutation requires a write-capable invocation"
        )
    with closing(sqlite3.connect(_binding_path(model))) as db, db:
        db.row_factory = sqlite3.Row
        if not write:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            yield db
            return
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS bindings (user_id TEXT, bot_id TEXT, group_id TEXT, "
            "uid TEXT, sr_uid TEXT, bb_uid TEXT, bbb_uid TEXT, zzz_uid TEXT, wd_uid TEXT, "
            "PRIMARY KEY (user_id, bot_id))"
        )
        for table in _tables(db):
            columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
            if "pp_uid" not in columns:
                db.execute(f"ALTER TABLE {table} ADD COLUMN pp_uid TEXT")
        if account:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(bindings)")}
            if "mys_id" not in columns:
                # The former reader and writer name their columns explicitly.
                # Preserve the composite key, rowids and every existing record.
                db.execute("ALTER TABLE bindings ADD COLUMN mys_id TEXT")
        yield db


def _tables(db):
    extra = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='binding_extra'"
    ).fetchone()
    return ("bindings", "binding_extra") if extra else ("bindings",)


def _enable_extra_rows(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS binding_extra (id INTEGER PRIMARY KEY, "
        "user_id TEXT NOT NULL, bot_id TEXT NOT NULL, group_id TEXT, uid TEXT, "
        "sr_uid TEXT, bb_uid TEXT, bbb_uid TEXT, zzz_uid TEXT, wd_uid TEXT, pp_uid TEXT, mys_id TEXT)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS binding_extra_owner ON binding_extra (user_id,bot_id)"
    )
    # A downgraded writer still allocates its implicit rowid from bindings alone.
    # Move a newly inserted primary row beyond the IDs reserved by the extra table.
    db.execute(
        "CREATE TRIGGER IF NOT EXISTS bindings_reserve_extra_ids AFTER INSERT ON bindings "
        "WHEN NEW.rowid <= (SELECT MAX(id) FROM binding_extra) BEGIN "
        "UPDATE bindings SET rowid=(SELECT MAX(id)+1 FROM binding_extra) WHERE rowid=NEW.rowid; END"
    )


def _checked_fields(data):
    if data.keys() - set(_FIELDS):
        raise MissingPort("unsupported binding fields")
    if any(v is not None and type(v) is not str for v in data.values()):
        raise ValueError("binding fields require strings or null")
    return {field: data[field] for field in _FIELDS if field in data}


def _where(owner_key, filters=None, *, mys_id="mys_id", pp_uid="pp_uid"):
    conditions = ["user_id=?", "bot_id=?"]
    params = list(owner_key)
    for field, value in (filters or {}).items():
        if field not in (*_FIELDS, "id"):
            raise MissingPort("unsupported binding query fields")
        column = {"id": "rowid", "mys_id": mys_id, "pp_uid": pp_uid}.get(field, field)
        conditions.append(f"{column} IS ?")
        params.append(value)
    return " AND ".join(conditions), params


def _update_rows(db, owner_key, fields, filters=None):
    from sqlalchemy.exc import OperationalError

    assignments = ", ".join(f"{field}=?" for field in fields)
    predicate, matches = _where(owner_key, filters)
    params = (*fields.values(), *matches)
    affected = 0
    for table in _tables(db):
        statement = f"UPDATE {table} SET {assignments} WHERE {predicate}"
        try:
            affected += db.execute(statement, params).rowcount
        except sqlite3.OperationalError as exc:
            raise OperationalError(statement, params, exc) from exc
    return affected


def _insert_row(db, owner_key, fields, *, extra):
    values = {"user_id": owner_key[0], "bot_id": owner_key[1], **fields}
    table = "bindings"
    if extra:
        if "binding_extra" not in _tables(db):
            _enable_extra_rows(db)
        table = "binding_extra"
        values["id"] = db.execute(
            "SELECT MAX(n)+1 FROM (SELECT MAX(rowid) n FROM bindings "
            "UNION ALL SELECT MAX(id) FROM binding_extra)"
        ).fetchone()[0]
    placeholders = ",".join("?" for _ in values)
    db.execute(f"INSERT INTO {table} ({','.join(values)}) VALUES ({placeholders})",
               tuple(values.values()))
    if extra:
        return values["id"]
    # An existing compatibility trigger can advance a newly inserted primary ID.
    return db.execute("SELECT rowid FROM bindings WHERE user_id=? AND bot_id=?", owner_key).fetchone()[0]


def _binding_write_owner(model):
    import plugin_orm

    if model not in _stores:
        raise MissingPort("binding writes require the registered binding model")
    _binding_path(model)
    if plugin_orm._bound.get() is not None or (
        plugin_orm._runtime is not None and plugin_orm._runtime.writer_task is asyncio.current_task()
    ):
        raise MissingPort("binding writes cannot join another database transaction")
    return _current.get()


def _add_binding_chunk(model, rows):
    from sqlalchemy import inspect
    from sqlalchemy.orm import Session, make_transient, make_transient_to_detached
    from sqlalchemy.orm.attributes import set_committed_value
    from sqlalchemy.orm.exc import StaleDataError, UnmappedInstanceError

    owner = _binding_write_owner(model)
    key = (owner.actor, owner.adapter) if owner else (None, None)
    changed = []
    pending = []
    updates = []
    # An unbound Session owns mapper state only. Every SQL operation goes through
    # the legacy binding transaction, never the plugin ORM's connection.
    with Session(autoflush=False, expire_on_commit=False) as unit:
        flushing = False
        try:
            with _transaction(model, *key, write=True, account=True) as db:
                for row in rows:
                    if type(row) is not model:
                        if inspect(row, raiseerr=False) is None:
                            raise UnmappedInstanceError(row)
                        raise MissingPort("batch requires the registered binding model")
                    if row in unit:
                        continue
                    state = inspect(row)
                    if not (state.transient or state.detached) or state.expired_attributes:
                        raise MissingPort("batch requires complete unbound binding instances")
                    if (row.user_id, row.bot_id) != key:
                        raise MissingPort("batch requires the current owner and adapter")
                    if state.transient:
                        if row.id is not None:
                            raise MissingPort("batch cannot allocate a caller-selected global binding ID")
                        fields = _checked_fields({k: getattr(row, k) for k in _FIELDS})
                        if fields["group_id"] and not owner.writable:
                            raise MissingPort("account fields do not grant group association writes")
                        pending.append((row, fields))
                    else:
                        if (state.identity != (row.id,) or type(row.id) is not int or
                            any(state.attrs[k].history.has_changes() for k in ("id", "user_id", "bot_id"))):
                            raise MissingPort("batch cannot change a binding identity")
                        dirty = {k for k in _FIELDS if state.attrs[k].history.has_changes()}
                        if not dirty <= vars(row).keys():
                            raise MissingPort("batch cannot flush deleted binding attributes")
                        fields = _checked_fields({k: getattr(row, k) for k in dirty})
                        if "group_id" in fields and not owner.writable:
                            raise MissingPort("account fields do not grant group association writes")
                        updates.append((row, fields))
                    unit.add(row)
                flushing = True
                for row, fields in updates:
                    if fields and not _update_rows(db, key, fields, {"id": row.id}):
                        raise StaleDataError("binding row no longer exists for this owner")
                    changed.append((row, row.id))
                if pending:
                    primary = db.execute("SELECT 1 FROM bindings WHERE user_id=? AND bot_id=?", key).fetchone()
                    for row, fields in pending:
                        assigned = _insert_row(db, key, fields, extra=bool(primary))
                        changed.append((row, assigned))
                        primary = True
        except Exception:
            if flushing:
                unit.rollback()  # Native failed flush expires the previously persistent objects.
            raise
    # Publish assigned IDs and clear SQLAlchemy history only after commit.
    for row, assigned in changed:
        if inspect(row).detached:
            make_transient(row)
        set_committed_value(row, "id", assigned)
        make_transient_to_detached(row)
        # An omitted nullable field stays unloaded on a flushed native instance,
        # but is not marked expired by a Session with expire_on_commit=False.
        inspect(row).expired_attributes.clear()


def _binding_conflict_sql(model, update_key, index_elements):
    from sqlalchemy import bindparam, column, table
    from sqlalchemy.dialects import sqlite

    names = ("id", "user_id", "bot_id", *_FIELDS)
    if any(type(k) is not str for k in update_key):
        raise MissingPort("binding upserts require named update columns")
    target = None
    if index_elements is not None:
        target = []
        for element in index_elements:
            if type(element) is str:
                target.append(element)
            else:
                name = next((n for n in names if element is model.__table__.c[n]
                             or element is getattr(model, n)), None)
                if name is None:
                    raise MissingPort("binding upserts require a binding column")
                target.append(name)
    stage = table("binding_upsert", *(column(n) for n in names), schema="temp")
    stmt = sqlite.insert(stage).values({n: bindparam(n) for n in names})
    stmt = stmt.on_conflict_do_update(
        index_elements=target, set_={k: stmt.excluded[k] for k in update_key}
    ).returning(*stage.c)
    return stmt.compile(dialect=sqlite.dialect())


def _upsert_binding_chunk(model, rows, update_key, index_elements):
    from sqlalchemy.exc import DBAPIError

    owner = _binding_write_owner(model)
    key = (owner.actor, owner.adapter) if owner else (None, None)
    with _transaction(model, *key, write=True, account=True) as db:
        # The legacy primary table has an extra UNIQUE(user_id, bot_id) and
        # stores the native id as rowid. Evaluate ON CONFLICT with the pinned
        # model's single primary key before mapping the result to either table.
        update_key = tuple(update_key)
        compiled = _binding_conflict_sql(model, update_key, index_elements)
        sql = str(compiled)
        db.execute("CREATE TEMP TABLE binding_upsert (id INTEGER PRIMARY KEY, "
                   "user_id TEXT NOT NULL, bot_id TEXT NOT NULL, "
                   + ",".join(f"{n} TEXT" for n in _FIELDS) + ")")
        for row in rows:
            if type(row) is not model:
                raise MissingPort("upsert requires the registered binding model")
            values = row.model_dump()
            if (values.get("user_id"), values.get("bot_id")) != key:
                raise MissingPort("upsert requires the current owner and adapter")
            _checked_fields({n: values[n] for n in _FIELDS if n in values})
            db.execute("DELETE FROM temp.binding_upsert")
            existing = None
            if values.get("id") is not None:
                for physical in _tables(db):
                    db.execute(
                        f"INSERT INTO temp.binding_upsert SELECT rowid,user_id,bot_id,{','.join(_FIELDS)} "
                        f"FROM {physical} WHERE user_id=? AND bot_id=? AND rowid=?",
                        (*key, values["id"]),
                    )
                existing = db.execute("SELECT group_id FROM temp.binding_upsert").fetchone()
            try:
                result = db.execute(sql, tuple(values.get(n) for n in compiled.positiontup)).fetchone()
            except sqlite3.DatabaseError as exc:
                raise DBAPIError.instance(sql, None, exc, sqlite3.Error, hide_parameters=True) from exc
            if existing is not None:
                changes = {n: result[n] for n in _FIELDS if n in update_key}
                if "group_id" in changes and not owner.writable:
                    if changes.pop("group_id") != existing["group_id"]:
                        raise MissingPort("account fields do not grant group association writes")
                if changes:
                    _update_rows(db, key, changes, {"id": result["id"]})
            else:
                if values.get("id") is not None:
                    raise MissingPort("upsert requires an existing owner binding for an explicit ID")
                if result["group_id"] and not owner.writable:
                    raise MissingPort("account fields do not grant group association writes")
                primary = db.execute("SELECT 1 FROM bindings WHERE user_id=? AND bot_id=?", key).fetchone()
                _insert_row(db, key, {n: result[n] for n in _FIELDS}, extra=bool(primary))


def _insert_binding(model, user_id, bot_id, data, *, unconditional):
    unassigned_id = "id" in data and data["id"] is None
    if unassigned_id:
        del data["id"]
    fields = _checked_fields(data)
    owner_key = (user_id, bot_id)
    with _transaction(model, *owner_key, write=True, account=True) as db:
        rows = [
            row for table in _tables(db)
            for row in db.execute(
                f"SELECT uid,mys_id,group_id FROM {table} WHERE user_id=? AND bot_id=?", owner_key
            )
        ]
        key = next((field for field in ("mys_id", "uid") if field in fields), None)
        update = not unconditional and any(key is None or r[key] == fields[key] for r in rows)
        if update and unassigned_id:
            raise MissingPort("an existing binding cannot be assigned a new identity")
        if "group_id" in fields and not _current.get().writable:
            group = fields["group_id"]
            if group or (update and any(r["group_id"] not in (None, "") for r in rows)):
                raise MissingPort("account fields do not grant group association writes")
        if update:
            _update_rows(db, owner_key, fields)
        else:
            _insert_row(db, owner_key, fields, extra=bool(rows))
    return 0


@contextmanager
def _uid_list(model, user_id, bot_id, game_name, *, new_group=None):
    with _transaction(model, user_id, bot_id, write=True, uid_write=True) as db:
        row = db.execute(
            "SELECT uid,sr_uid,bb_uid,bbb_uid,zzz_uid,wd_uid,pp_uid FROM bindings "
            "WHERE user_id=? AND bot_id=?",
            (user_id, bot_id),
        ).fetchone()
        # Native validates the game only when a row exists or an insert proceeds.
        column = model.get_gameid_name(game_name) if row else None
        raw = row[column] if row and column in _COLUMNS else None
        values = _split_uids(raw)

        def save():
            field = column or model.get_gameid_name(game_name)
            if field not in _COLUMNS:
                raise ValueError("not a stored game UID column")
            value = "_".join(values) or None
            if row:
                _update_rows(db, (user_id, bot_id), {field: value})
            else:
                # insert_uid uses the supplied group only when creating the first row.
                if not _current.get().writable and not (
                    new_group is None or (type(new_group) is str and new_group == "")
                ):
                    raise MissingPort(
                        "UID authority does not include a group association"
                    )
                db.execute(
                    f"INSERT INTO bindings (user_id,bot_id,group_id,{field}) VALUES (?,?,?,?)",
                    (user_id, bot_id, new_group, value),
                )

        yield values, save


def _split_uids(value):
    return [uid for uid in value.split("_") if uid] if isinstance(value, str) else []


class GsBind:
    @classmethod
    def _from_storage(cls, values):
        row = cls()
        vars(row).update(values)
        return row

    @classmethod
    def get_gameid_name(cls, game_name=None):
        column = "uid" if not game_name or game_name == "gs" else f"{game_name}_uid"
        if column not in _COLUMNS and not hasattr(cls, column):
            raise ValueError(
                f"{cls.__name__} 不存在字段 {column!r} (game_name={game_name!r})；"
                "game_name 只能是模型上真实存在的游戏 UID 列短名"
                "（如 None/'gs'/'sr'/'zzz'/'bb'/'bbb'/'wd'），"
                "米游社账号维度请用 mys_id 等字段查询，不要传 game_name='account'"
            )
        return column

    @classmethod
    async def select_data(cls, user_id, bot_id=None):
        rows = cls._read_rows(user_id, bot_id, first=True)
        return rows[0] if rows else None

    @classmethod
    async def select_data_list(cls, user_id, bot_id=None):
        return cls._read_rows(user_id, bot_id) or None

    @classmethod
    def _read_rows(cls, user_id, bot_id, *, first=False, filters=None):
        owner = _current.get()
        if bot_id is None and owner is not None and filters is None:
            bot_id = owner.adapter
        account = filters is not None or bool(owner and owner.account_records)
        with _transaction(cls, user_id, bot_id, account=account) as db:
            rows = []
            for table in _tables(db):
                columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                # A read never upgrades a previous worker's database.
                mys_id = "mys_id" if account and "mys_id" in columns else "NULL"
                pp_uid = "pp_uid" if "pp_uid" in columns else "NULL"
                predicate, params = _where((user_id, bot_id), filters, mys_id=mys_id, pp_uid=pp_uid)
                if not columns:
                    continue
                cursor = db.execute(
                    "SELECT rowid AS id, user_id, bot_id, group_id, uid, sr_uid, bb_uid, "
                    f"bbb_uid, zzz_uid, wd_uid, {pp_uid} AS pp_uid, {mys_id} AS mys_id FROM {table} "
                    f"WHERE {predicate} ORDER BY rowid", params
                )
                for row in cursor:
                    rows.append(cls._from_storage(dict(row)))
                    if first:
                        return rows
            return rows

    @classmethod
    async def select_rows(cls, distinct=False, **filters):
        # Each materialized row has a distinct database id.
        user_id, bot_id = filters.pop("user_id", None), filters.pop("bot_id", None)
        return cls._read_rows(user_id, bot_id, filters=filters)

    @classmethod
    async def base_select_data(cls, **filters):
        user_id, bot_id = filters.pop("user_id", None), filters.pop("bot_id", None)
        rows = cls._read_rows(user_id, bot_id, first=True, filters=filters)
        return rows[0] if rows else None

    @classmethod
    async def data_exist(cls, **filters):
        return (await cls.base_select_data(**filters)) is not None

    @classmethod
    async def update_data_by_data(cls, select_data, update_data):
        return cls._update_matching(select_data, update_data, skip_empty=True, explicit_owner=True)

    @classmethod
    async def update_data_by_xx(cls, by, **data):
        return cls._update_matching(by, data, skip_empty=False, explicit_owner=True)

    @classmethod
    def _role_update_target(cls, uid, game_name, data):
        owner = _binding_write_owner(cls)
        if owner is None or type(uid) is not str or not uid:
            raise MissingPort(
                "binding updates require a private owner and a role identifier"
            )
        if "group_id" in data:
            raise MissingPort(
                "a role identifier does not authorize changing a group association"
            )
        column = cls.get_gameid_name(game_name)
        if column not in _COLUMNS:
            raise ValueError("not a stored game UID column")
        return owner, column

    @classmethod
    async def update_data_by_uid_without_bot_id(cls, uid, game_name=None, **data):
        owner, column = cls._role_update_target(uid, game_name, data)
        return cls._update_matching(
            {"user_id": owner.actor, "bot_id": owner.adapter, column: uid},
            data,
            skip_empty=False,
        )

    @classmethod
    async def update_data_by_uid(cls, uid, bot_id=None, game_name=None, **data):
        owner, column = cls._role_update_target(uid, game_name, data)
        if bot_id is not None and bot_id != owner.adapter:
            raise MissingPort("binding update requires the current adapter")
        if "user_id" in data and data["user_id"] != owner.actor:
            raise MissingPort("binding update requires the current user")
        explicit_user = "user_id" in data
        data.pop("user_id", None)
        key = (owner.actor, owner.adapter)
        with _transaction(cls, *key, write=True, account=True) as db:
            predicate, params = _where(key, {column: uid})
            exists = any(
                db.execute(
                    f"SELECT 1 FROM {table} WHERE {predicate} LIMIT 1", params
                ).fetchone()
                for table in _tables(db)
            )
            if exists:
                fields = _checked_fields(data)
                if explicit_user:
                    fields["user_id"] = owner.actor
                _update_rows(db, key, fields, {column: uid})
            else:
                if not explicit_user or bot_id is None:
                    raise MissingPort(
                        "new binding requires the current user and adapter"
                    )
                if data.get("id") is None:
                    data.pop("id", None)
                # Native full_insert_data overwrites the selected game column with uid.
                fields = _checked_fields({**data, column: uid})
                primary = db.execute(
                    "SELECT 1 FROM bindings WHERE user_id=? AND bot_id=?", key
                ).fetchone()
                _insert_row(db, key, fields, extra=bool(primary))
        return 0

    @classmethod
    def _update_matching(cls, select_data, update_data, *, skip_empty, explicit_owner=False):
        filters = dict(select_data)
        owner_key = (filters.pop("user_id", None), filters.pop("bot_id", None))
        values = dict(update_data)
        identity = {}
        if explicit_owner and values.keys() & {"user_id", "bot_id"}:
            # Only the caller's complete selector can justify repeating the
            # same identity. A role-only lookup cannot supply that evidence.
            owner = _current.get()
            if (not owner or not all(type(part) is str and part for part in owner_key)
                    or owner_key != (owner.actor, owner.adapter)):
                raise MissingPort("binding identity requires the current user and adapter")
            for key, expected in zip(("user_id", "bot_id"), owner_key):
                if key in values:
                    value = values.pop(key)
                    if type(value) is not str or value != expected:
                        raise MissingPort("binding updates cannot change the owner")
                    identity[key] = expected
        fields = {**_checked_fields(values), **identity}
        write = bool(fields) or not skip_empty
        with _transaction(cls, *owner_key, write=write, account=True) as db:
            if not write:
                _where(owner_key, filters)
                return -1
            if "group_id" in fields and not _current.get().writable:
                raise MissingPort("account fields do not grant group association writes")
            _update_rows(db, owner_key, fields, filters)
            return 0

    @classmethod
    async def delete_row(cls, **filters):
        owner_key = (filters.pop("user_id", None), filters.pop("bot_id", None))
        with _transaction(cls, *owner_key, write=True, account=True) as db:
            predicate, params = _where(owner_key, filters)
            tables = _tables(db)
            if not _current.get().writable:
                for table in tables:
                    if db.execute(
                        f"SELECT 1 FROM {table} WHERE {predicate} AND group_id <> '' LIMIT 1",
                        params,
                    ).fetchone():
                        raise MissingPort("account fields do not grant group association writes")
            primary = db.execute(
                f"SELECT rowid FROM bindings WHERE {predicate}", params
            ).fetchone()
            deleted = 0
            successor = None
            if "binding_extra" in tables:
                deleted = db.execute(f"DELETE FROM binding_extra WHERE {predicate}", params).rowcount
                if primary:
                    successor = db.execute(
                        "SELECT * FROM binding_extra WHERE user_id=? AND bot_id=? ORDER BY id LIMIT 1",
                        owner_key,
                    ).fetchone()
            if primary:
                if successor is None:
                    db.execute("DELETE FROM bindings WHERE rowid=?", (primary[0],))
                else:
                    # Older workers only see the primary table. Move the next surviving row
                    # there atomically, preserving both its public ID and the old reader's view.
                    columns = ",".join(f"{field}=?" for field in _FIELDS)
                    values = tuple(successor[field] for field in _FIELDS)
                    db.execute(
                        f"UPDATE bindings SET rowid=?,{columns} WHERE rowid=?",
                        (successor["id"], *values, primary[0]),
                    )
                    db.execute("DELETE FROM binding_extra WHERE id=?", (successor["id"],))
            return int(bool(primary or deleted))

    @classmethod
    async def insert_data(cls, user_id, bot_id, **data):
        return _insert_binding(cls, user_id, bot_id, data, unconditional=False)

    @classmethod
    async def full_insert_data(cls, **data):
        user_id, bot_id = data.pop("user_id", None), data.pop("bot_id", None)
        return _insert_binding(cls, user_id, bot_id, data, unconditional=True)

    @classmethod
    async def delete_data(cls, user_id, bot_id, **data):
        from sqlalchemy.exc import InvalidRequestError

        with _transaction(cls, user_id, bot_id, write=True, account=True):
            # Native passes a newly constructed, unpersisted instance to Session.delete.
            raise InvalidRequestError("binding instance is not persisted")

    @classmethod
    async def bind_exists(cls, user_id, bot_id):
        return bool(await cls.select_data(user_id, bot_id))

    @classmethod
    async def get_bind_group_list(cls, user_id, bot_id):
        row = await cls.select_data(user_id, bot_id)
        return row.group_id.split("_") if row and row.group_id else []

    @classmethod
    async def get_bind_group(cls, user_id, bot_id):
        groups = await cls.get_bind_group_list(user_id, bot_id)
        return groups[0] if groups else None

    @classmethod
    async def update_data(cls, user_id, bot_id, **data):
        if data.keys() != {"group_id"}:
            fields = _checked_fields(data)
            with _transaction(cls, user_id, bot_id, write=True, account=True) as db:
                if "group_id" in data and not _current.get().writable:
                    raise MissingPort("account fields do not grant group association writes")
                _update_rows(db, (user_id, bot_id), fields)
                # Native BaseModel.update_data does not inspect rowcount.
                return 0
        owner = _current.get()
        group = data["group_id"]
        empty_group = group is None or (type(group) is str and not group)
        key = (user_id, bot_id)
        if owner and not owner.writable and owner.uid_write and empty_group:
            if type(user_id) is not str or type(bot_id) is not str:
                raise MissingPort("group normalization requires an explicit owner")
            rows = await cls.select_data_list(user_id, bot_id)
            if all(row.group_id == group for row in rows or ()):
                return 0
        with _transaction(cls, *key, write=True, uid_write=empty_group) as db:
            if not owner.writable:
                # A direct lookup may normalize NULL to '' or vice versa.
                # Check all rows under the write lock before changing any.
                for table in _tables(db):
                    if db.execute(
                        f"SELECT 1 FROM {table} WHERE user_id=? AND bot_id=? AND group_id COLLATE BINARY <> '' LIMIT 1", key
                    ).fetchone():
                        raise MissingPort("UID authority cannot remove a group association")
            _update_rows(db, key, data)
            return 0

    @classmethod
    async def get_uid_list_by_game(cls, user_id, bot_id, game_name=None):
        row = await cls.select_data(user_id, bot_id)
        if row is None:
            return None
        return _split_uids(getattr(row, cls.get_gameid_name(game_name), None)) or None

    @classmethod
    async def get_uid_by_game(cls, user_id, bot_id, game_name=None):
        values = await cls.get_uid_list_by_game(user_id, bot_id, game_name)
        return values[0] if values else None

    @classmethod
    async def insert_uid(
        cls,
        user_id,
        bot_id,
        uid,
        group_id=None,
        lenth_limit=None,
        is_digit=True,
        game_name=None,
    ):
        with _uid_list(cls, user_id, bot_id, game_name, new_group=group_id) as (values, save):
            if lenth_limit and len(uid) != lenth_limit:
                return -1
            if not is_digit and type(uid) is str and not uid:
                return -1
            if not _current.get().writable and (
                type(uid) is not str
                or not uid.isascii()
                or not uid.isdigit()
                or len(uid) > 32
            ):
                return -3
            if is_digit and not uid.isdigit():
                return -3
            if not uid:
                return -1
            if uid in values:
                return -2
            values.append(uid)
            save()
        return 0

    @classmethod
    async def delete_uid(cls, user_id, bot_id, uid, game_name=None):
        with _uid_list(cls, user_id, bot_id, game_name) as (values, save):
            if uid not in values:
                return -1
            values.remove(uid)
            save()
        return 0

    @classmethod
    async def switch_uid_by_game(cls, user_id, bot_id, uid=None, game_name=None):
        with _uid_list(cls, user_id, bot_id, game_name) as (values, save):
            if not values:
                return -1
            if len(values) < 2:
                return -3
            if not uid:
                values.append(values.pop(0))
            elif uid not in values:
                return -2
            else:
                values.remove(uid)
                values.insert(0, uid)
            save()
        return 0


def install(package, data_root):
    from plugin_account_models import GsBindFields
    from plugin_data_store import storage_lifetime
    from plugin_orm_models import BaseIDModel, BaseBotIDModel, BaseModel, Bind
    from sqlalchemy.orm import make_transient_to_detached, registry

    # The legacy bindings file has a composite primary key. Keep its row model
    # outside the ORM's schema migrations while retaining SQLModel semantics.
    # Native plugins enumerate direct subclasses of Bind. Only the concrete
    # table belongs in that list, never the registry isolation helper.
    class BindingSchema(GsBindFields, registry=registry()):
        pass

    class ProfileBindings(GsBind, BindingSchema, Bind, table=True):
        __tablename__ = "gsbind"
        path: ClassVar[Path] = Path(data_root) / "bindings.sqlite3"

        @classmethod
        async def _add_chunk(cls, datas):
            await asyncio.sleep(0)  # Yield before the next independently committed chunk.
            _add_binding_chunk(cls, datas)

        @classmethod
        async def _upsert_chunk(cls, datas, update_key, index_elements):
            if datas:
                await asyncio.sleep(0)
                _upsert_binding_chunk(cls, datas, update_key, index_elements)

        @classmethod
        def _from_storage(cls, values):
            # SQLAlchemy materializes loaded rows without marking fields as
            # explicitly supplied by a caller.
            row = cls(**values)
            row.model_fields_set.clear()
            make_transient_to_detached(row)
            return row

    _stores[ProfileBindings] = (ProfileBindings.path, storage_lifetime())

    # These upstream class methods use the plugin ORM, whose owner-specific
    # databases do not contain the legacy binding table. Only the adapters
    # above (and the separately installed inventory port) may access its rows.
    async def unavailable(cls, *args, **kwargs):
        raise MissingPort("binding operation needs a scoped storage adapter")

    bases = (Bind, BaseModel, BaseBotIDModel, BaseIDModel)
    for base in bases:
        for name, method in vars(base).items():
            if (isinstance(method, classmethod) and name not in {"batch_insert_data", "batch_insert_data_with_update"}
                    and name not in vars(ProfileBindings) and not hasattr(GsBind, name)):
                setattr(ProfileBindings, name, classmethod(unavailable))

    ProfileBindings.__name__ = ProfileBindings.__qualname__ = "GsBind"
    ProfileBindings.__module__ = "gsuid_core.utils.database.models"
    package("gsuid_core.utils.database")
    models = package("gsuid_core.utils.database.models")
    for base in bases:
        setattr(models, base.__name__, base)
    models.GsBind = ProfileBindings
    package("gsuid_core.utils.database.api").get_uid = get_uid
