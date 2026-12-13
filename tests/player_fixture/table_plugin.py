"""A registered plugin table exercised through the public management API."""

from sqlmodel import Field, SQLModel

from gsuid_core.webconsole.mount_app import (
    GsAdminModel,
    PageSchema,
    get_caller_plugin_name,
    site,
)
from gsuid_core.utils.database import admin_api as api, csv_import as csv


class InventoryItem(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    label: str = Field(title="Label", unique=True)
    quantity: int = 0


class InventoryAdmin(GsAdminModel):
    model = InventoryItem
    page_schema = PageSchema(label="Inventory", icon="sample")


assert site.register_admin(InventoryAdmin, InventoryAdmin) is InventoryAdmin
TABLE = InventoryItem.__tablename__


def caller():
    return get_caller_plugin_name()


async def observe():
    assert caller() == "Inventory"
    plugin = api.get_plugin_databases("Inventory")
    assert plugin is not None and len(plugin.tables) == 1
    assert plugin.tables[0].model_class is InventoryItem
    assert api.get_table_info(TABLE).table_title == "Inventory"
    assert api.get_table_info("unknown_table") is None
    assert api.get_plugin_databases("not_installed") is None
    created = await api.create_record(TABLE, dict(label="=sample", quantity=7))
    assert created == {"id": 1, "label": "=sample", "quantity": 7}
    assert await api.create_record(TABLE, {"label": "=sample"}) is None
    assert await api.update_record(TABLE, 99, {"quantity": 4}) is None
    updated = await api.update_record(TABLE, 1, {"quantity": 9, "ignored": 3})
    assert updated["quantity"] == 9
    merged = await csv.import_table_csv(
        TABLE, b"id,label,quantity\n1,'=sample,10\n2,other,20\n", "merge", TABLE
    )
    assert (merged.inserted, merged.updated) == (1, 1)
    filtered = await api.get_table_data(
        TABLE, 0, 900, search="sam", search_columns="label"
    )
    assert filtered.total == 1 and filtered.items[0] == dict(updated, quantity=10)
    assert (filtered.page, filtered.per_page) == (1, 500)
    by_quantity = await api.get_table_data(
        TABLE, filter_columns="quantity", filter_values="20"
    )
    assert [row["id"] for row in by_quantity.items] == [2]
    invalid = []
    for payload, confirm in (
        (b"id,label\n2,other\n", "wrong"),
        (b"id,label\n1,x\n1,y\n", TABLE),
        (b"id,label,quantity\n2,item,NaN\n", TABLE),
        (b"id,extra\n2,bad\n", TABLE),
    ):
        try:
            await csv.import_table_csv(TABLE, payload, "merge", confirm)
        except csv.CsvImportError as exc:
            invalid.append((exc.key, exc.params, csv.import_error_text(exc)))
    assert len(invalid) == 4
    from sqlalchemy.exc import IntegrityError

    try:
        await csv.import_table_csv(
            TABLE, b"id,label\n1,same\n2,same\n", "replace", TABLE
        )
    except IntegrityError:
        pass
    else:
        raise AssertionError("replace accepted a duplicate unique value")
    exported = b"".join([chunk async for chunk in api.iter_table_csv(TABLE)])
    assert exported == b"\xef\xbb\xbfid,label,quantity\n1,'=sample,10\n2,other,20\n"
    assert await api.delete_record(TABLE, 2)
    assert not await api.delete_record(TABLE, 2)
    raw = "id,label,quantity\n" + "".join(f"{i},record{i},{i}\n" for i in range(1, 205))
    replaced = await csv.import_table_csv(TABLE, raw.encode(), "replace", TABLE)
    chunks = [chunk async for chunk in api.iter_table_csv(TABLE)]
    assert len(chunks) == 3 and b"".join(chunks) == api.CSV_BOM + raw.encode()
    return dict(
        metadata=plugin.to_dict(),
        created=created,
        updated=updated,
        merged=merged.to_dict(),
        replaced=replaced.to_dict(),
        invalid=invalid,
        filtered=filtered.to_dict(),
        export_bytes=list(map(len, chunks)),
        total=(await api.get_table_data(TABLE)).total,
    )
