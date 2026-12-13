"""Exercise a Core code rollback on a new SQLite database using two frozen archives."""

import argparse
import asyncio
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile


def unpack(path, expected, parent):
    with path.open("rb") as stream:
        if sha256(stream.read()).hexdigest() != expected:
            raise ValueError("Core archive digest mismatch")
        stream.seek(0)
        with ZipFile(stream) as archive:
            if json.loads(archive.read("ygl-plugin.json"))["role"] != "core":
                raise ValueError("expected a Core archive")
            archive.extractall(parent / "core_subject")


def open_database(package_parent, db_path):
    sys.path.insert(0, str(package_parent))
    from core_subject.infrastructure.sqlite.database import SQLiteDatabase
    from core_subject.infrastructure.sqlite.migrations import MigrationChecksumError

    database = SQLiteDatabase(db_path)
    try:
        return {"schema": database.initialize()}
    except MigrationChecksumError as exc:
        return {"error": type(exc).__name__, "reason": str(exc)}
    finally:
        asyncio.run(database.executor.close())


def reopen(package_parent, database):
    result = subprocess.check_output(
        [sys.executable, "-IB", __file__, "--open", package_parent, database], text=True
    )
    return json.loads(result)


def exercise(args, root):
    baseline, candidate = root / "baseline", root / "candidate"
    unpack(args.baseline, args.baseline_sha256, baseline)
    unpack(args.candidate, args.candidate_sha256, candidate)
    dbfile, snapshot = root / "fixture.db", root / "before.db"
    first = reopen(baseline, dbfile)
    assert "schema" in first
    with closing(sqlite3.connect(dbfile)) as db, closing(sqlite3.connect(snapshot)) as copy:
        db.execute("CREATE TABLE fixture_sentinel(value INTEGER)")
        db.execute("INSERT INTO fixture_sentinel VALUES(47)")
        db.commit()
        db.backup(copy)

    upgraded = reopen(candidate, dbfile)
    assert "schema" in upgraded
    code_only = reopen(baseline, dbfile)
    restored = reopen(baseline, snapshot)
    assert restored == first
    for path in (dbfile, snapshot):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT value FROM fixture_sentinel").fetchall() == [(47,)]
    return {
        "baseline_archive": args.baseline_sha256, "candidate_archive": args.candidate_sha256,
        "baseline": first, "candidate": upgraded, "code_only": code_only,
        "restored_snapshot": restored,
    }


if __name__ == "__main__":
    if sys.argv[1:2] == ["--open"]:
        print(json.dumps(open_database(Path(sys.argv[2]), Path(sys.argv[3]))))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        for name in ("baseline", "candidate"):
            parser.add_argument("--" + name, type=Path, required=True)
            parser.add_argument("--" + name + "-sha256", required=True)
        with TemporaryDirectory() as tmp:
            result = exercise(parser.parse_args(), Path(tmp).resolve())
        print(json.dumps(result, indent=2))
        if "error" in result["code_only"]:
            raise SystemExit(1)
