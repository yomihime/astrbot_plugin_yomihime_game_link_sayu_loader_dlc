"""Table management for the current plugin registration and its scoped ORM."""

import asyncio

from sqlalchemy import func
from sqlmodel import select

import plugin_orm
from port_errors import Unsupported


def _collect_admin_models():
    from gsuid_core.utils.database import admin_api as api
    from gsuid_core.webconsole.mount_app import site

    groups, seen = {}, set()
    for plugin, pages in site.plugins_page.items():
        for page in pages:
            model = getattr(page, "model", None)
            if model is None:
                continue
            name = getattr(model, "__tablename__", model.__name__)
            if name in seen:
                continue
            seen.add(name)
            title = getattr(getattr(page, "page_schema", None), "label", name)
            groups.setdefault(plugin, []).append(
                api.DatabaseTableInfo(
                    name, title, api._extract_columns_from_model(model), model
                )
            )
    return groups


def _authority():
    # Management cannot be inferred from an account, UID or preference grant.
    # Check before resolving a table or resuming a partially consumed stream.
    access = plugin_orm._runtime.access(True)
    access.check()
    if not access.startup and not access.origin.writable:
        raise Unsupported(
            "table management requires a private database management grant"
        )
    return access


def _filters(info, search, search_columns, filter_columns, filter_values):
    from gsuid_core.utils.database.admin_api import _build_where_clause

    return _build_where_clause(
        info.model_class, info, search, search_columns, filter_columns, filter_values
    )


def _row(info, record):
    from gsuid_core.utils.database.admin_api import _serialize_cell

    return {
        column.name: _serialize_cell(getattr(record, column.name), column.col_type)
        for column in info.columns
        if hasattr(record, column.name)
    }


@plugin_orm.with_read_session
async def _page(model, session, info, where, page, limit):
    from gsuid_core.utils.database.admin_api import PaginatedData

    count, rows = select(func.count()).select_from(model), select(model)
    if where is not None:
        count, rows = count.where(where), rows.where(where)
    total = (await session.execute(count)).scalar() or 0
    result = await session.execute(rows.offset((page - 1) * limit).limit(limit))
    return PaginatedData(
        [_row(info, row) for row in result.scalars()], total, page, limit
    )


async def get_table_data(
    table_name,
    page=1,
    per_page=20,
    search="",
    search_columns="",
    filter_columns="",
    filter_values="",
):
    from gsuid_core.utils.database.admin_api import PaginatedData, get_table_info

    _authority()
    page, per_page = max(1, page), min(500, max(1, per_page))
    info = get_table_info(table_name)
    if info is None:
        return PaginatedData([], 0, page, per_page)
    where = _filters(info, search, search_columns, filter_columns, filter_values)
    return await _page(info.model_class, info, where, page, per_page)


@plugin_orm.with_read_session
async def _batch(model, session, query, columns):
    from gsuid_core.utils.database.admin_api import _row_cells, _row_mapping

    rows = (await session.execute(query)).scalars().all()
    cursor = _row_mapping(rows[-1]).get("id") if rows else None
    return [_row_cells(item, columns) for item in rows], cursor


async def iter_table_csv(
    table_name, search="", search_columns="", filter_columns="", filter_values=""
):
    from gsuid_core.utils.database import admin_api as api

    access = _authority()
    info = api.get_table_info(table_name)
    if info is None:
        return
    yield api.CSV_BOM + api.encode_csv_rows([[col.name for col in info.columns]])
    where = _filters(info, search, search_columns, filter_columns, filter_values)
    model = info.model_class
    pk = api._pk_column(model)
    last, offset = None, 0
    while True:
        await asyncio.sleep(0)
        access.check()
        query = select(model)
        if where is not None:
            query = query.where(where)
        if pk is None:
            query = query.offset(offset)
        else:
            query = query.order_by(pk)
            if last is not None:
                query = query.where(pk > last)
        rows, last = await _batch(
            model, query.limit(api.CSV_EXPORT_BATCH), info.columns
        )
        if not rows:
            return
        chunk = await asyncio.to_thread(api.encode_csv_rows, rows)
        access.check()
        yield chunk
        if pk is not None and (
            isinstance(last, bool) or not isinstance(last, (str, int))
        ):
            raise RuntimeError("csv export keyset requires str|int id")
        if len(rows) < api.CSV_EXPORT_BATCH:
            return
        offset += len(rows)


@plugin_orm.with_session
async def _change(model, session, info, operation, key, data):
    if operation == "create":
        record = model(**data)
        session.add(record)
    else:
        column = getattr(model, "id", None)
        if column is None and info.columns:
            column = getattr(model, info.columns[0].name, None)
        if column is None:
            return False if operation == "delete" else None
        result = await session.execute(select(model).where(column == key))
        record = result.scalar_one_or_none()
        if record is None:
            return False if operation == "delete" else None
        if operation == "delete":
            await session.delete(record)
            return True
        for name, value in data.items():
            if hasattr(record, name):
                setattr(record, name, value)
    await session.flush()
    await session.refresh(record)
    return _row(info, record)


async def _mutate(table_name, operation, key=None, data=None):
    from gsuid_core.utils.database.admin_api import get_table_info
    from sqlalchemy.exc import IntegrityError

    _authority()
    info = get_table_info(table_name)
    if info is not None:
        try:
            return await _change(info.model_class, info, operation, key, data)
        except IntegrityError:
            # A constraint violation has rolled back. Preserve the native
            # negative result without swallowing authorization or task errors.
            return False if operation == "delete" else None
    return False if operation == "delete" else None


async def create_record(table_name, data):
    return await _mutate(table_name, "create", data=data)


async def update_record(table_name, record_id, data):
    return await _mutate(table_name, "update", record_id, data)


async def delete_record(table_name, record_id):
    return await _mutate(table_name, "delete", record_id)


@plugin_orm.with_session
async def _apply(model, session, fields, prepared, mode):
    from gsuid_core.utils.database.csv_import import apply_import_rows

    return await apply_import_rows(session, model, fields, prepared, mode)


async def _commit_import(model_class, fields, prepared, mode):
    _authority()
    return await _apply(model_class, fields, prepared, mode)
