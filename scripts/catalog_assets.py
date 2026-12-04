"""Build the public query vocabulary from the fixed plugin's published mappings."""

import hashlib
import json
from pathlib import Path
from zipfile import ZipFile


def catalog_index(snapshot, lock):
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
            index = {}
            for category, spec in declarations.items():
                values = json.loads(archive.read(spec["path"])).values()
                if "value_field" in spec:
                    values = [row.get(spec["value_field"]) for row in values]
                index[category] = sorted(
                    {v for v in values if isinstance(v, str) and v}
                )
    if any(
        not group or not all(type(v) is str and 0 < len(v) <= 80 for v in group)
        for group in index.values()
    ):
        raise ValueError("invalid pinned public catalog")
    return ("NAMES = " + repr(index) + "\n").encode("utf-8")
