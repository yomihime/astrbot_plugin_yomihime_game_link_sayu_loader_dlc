"""Build the public query vocabulary from the fixed plugin's published mappings."""

import hashlib
import json
from pathlib import Path
from zipfile import ZipFile


def catalog_tables(snapshot, lock):
    declarations = json.loads(
        (Path(__file__).resolve().parents[1] / "profiles/public_catalogs.json").read_bytes()
    ).get(lock["package"])
    if declarations is None:
        return None
    snapshot = Path(snapshot)
    with snapshot.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != lock["snapshot_sha256"]:
            raise ValueError("unexpected catalog source archive")
        stream.seek(0)
        with ZipFile(stream) as archive:
            return {category: (spec, json.loads(archive.read(spec["path"])))
                    for category, spec in declarations.items()}


def catalog_index(snapshot, lock):
    tables = catalog_tables(snapshot, lock)
    if tables is None:
        return None
    index = {}
    for category, (spec, table) in tables.items():
        values = table.values()
        if "value_field" in spec:
            values = [row.get(spec["value_field"]) for row in values]
        index[category] = sorted({v for v in values if isinstance(v, str) and v})
    if any(
        not group or not all(type(v) is str and 0 < len(v) <= 80 for v in group)
        for group in index.values()
    ):
        raise ValueError("invalid pinned public catalog")
    return ("NAMES = " + repr(index) + "\n").encode("utf-8")


def public_ids(snapshot, lock):
    tables = catalog_tables(snapshot, lock)
    if tables is None:
        return {}
    ids = {}
    for spec, table in tables.values():
        if "id_category" in spec:
            if not table or not all(key.isascii() and key.isdecimal() for key in table):
                raise ValueError("invalid published ID mapping")
            ids[spec["id_category"]] = tuple(sorted(table))
    return ids
