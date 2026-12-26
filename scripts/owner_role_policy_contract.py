"""Assert isolated account-role SQLModel storage with a second plugin schema.

Run using the Waves interpreter/dependency lock. Pass the exact packaged worker
whose profile-local ORM implementation should be checked.
"""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import sqlite3
from contextlib import closing
import sys
import tempfile
from unittest import TestCase


async def check(work):
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import install
    from service_settings import management_scope
    from sqlmodel import Field, select
    from sqlalchemy import text, update
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    profile = work / "private"
    source = work / "plugins"
    source.mkdir()
    install("Shelf", "shelf", profile, source_root=source)
    runtime = PluginRuntime(profile)
    runtime.install(source, "Shelf")
    from gsuid_core.utils.database import base_models as base

    class ReadingPosition(base.BaseModel, table=True):
        __module__ = "plugins.Shelf.models"
        uid: str = Field(index=True)
        chapter: int
        bookmark: str

    class SharedReadingPosition(base.BaseModel, table=True):
        __module__ = "plugins.Shelf.models"
        uid: str = Field(index=True)
        chapter: int = Field(unique=True)

    class LibraryAdmin(base.BaseIDModel, table=True):
        __module__ = "plugins.Shelf.models"
        uid: str = Field(index=True)
        chapter: int

    @base.with_session
    async def insert(cls, session, user_id, bot_id, uid, **values):
        session.add(cls(user_id=user_id, bot_id=bot_id, uid=uid, **values))

    @base.with_read_session
    async def read(cls, session, user_id, bot_id, uid):
        return (
            (
                await session.execute(
                    select(cls.bookmark).where(
                        cls.user_id == user_id, cls.bot_id == bot_id, cls.uid == uid
                    )
                )
            )
            .scalars()
            .first()
        )

    @base.with_session
    async def reset_chapters(cls, session, user_id, bot_id, uid):
        # An otherwise ordinary bulk method must leave a second role untouched.
        await session.execute(
            update(cls)
            .where(cls.user_id == user_id, cls.bot_id == bot_id)
            .values(bookmark="reset")
        )

    @base.with_read_session
    async def list_books(cls, session, user_id, bot_id, uid):
        return list((await session.execute(select(cls.uid).order_by(cls.id))).scalars())

    @base.with_session
    async def move_id(cls, session, user_id, bot_id, uid, physical=False):
        if physical:
            await session.execute(text("UPDATE readingposition SET rowid=10 WHERE uid=:uid"), {"uid": uid})
        else:
            await session.execute(update(cls).where(cls.uid == uid).values(id=10))

    @base.with_session
    async def restore_book(cls, session, user_id, bot_id, uid):
        await session.execute(
            sqlite_insert(cls)
            .prefix_with("OR REPLACE")
            .values(
                id=1,
                user_id=user_id,
                bot_id=bot_id,
                uid=uid,
                bookmark="restored",
                chapter=2,
            )
        )

    with management_scope(writable=True):
        async with runtime.orm.startup():
            await runtime.orm.migrate()
    assert (
        ReadingPosition in runtime.orm.role_models
        and LibraryAdmin not in runtime.orm.role_models
    )
    raises = TestCase().assertRaises
    with binding_scope("reader", "library", True, uid_write=True):
        with raises(Unsupported):
            await read(ReadingPosition, "reader", "library", "book")
    with binding_scope("reader", "library", True, account_records=True):
        await insert(
            ReadingPosition, "reader", "library", "book", chapter=1, bookmark="intro"
        )
        await insert(
            ReadingPosition, "reader", "library", "book2", chapter=3, bookmark="middle"
        )
        assert await read(ReadingPosition, "reader", "library", "book") == "intro"
        assert await list_books(ReadingPosition, "reader", "library", "book") == [
            "book",
            "book2",
        ]
        for physical in (False, True):
            with raises(Unsupported):
                await move_id(ReadingPosition, "reader", "library", "book", physical)
        with raises(Unsupported):
            await restore_book(ReadingPosition, "reader", "library", "book2")
        with raises(Unsupported):
            await read(ReadingPosition, "other", "library", "book")
        with raises(Unsupported):
            await read(ReadingPosition, "reader", "different", "book")
        with raises(Unsupported):
            await reset_chapters(ReadingPosition, "reader", "library", "book")
        assert await read(ReadingPosition, "reader", "library", "book") == "intro"
        assert await read(ReadingPosition, "reader", "library", "book2") == "middle"
        with raises(Unsupported):
            await insert(SharedReadingPosition, "reader", "library", "book", chapter=3)
        old_path = runtime.orm.access().path
    for actor, adapter in (("other", "library"), ("reader", "different")):
        with binding_scope(actor, adapter, True, account_records=True):
            assert await read(ReadingPosition, actor, adapter, "book") is None
    with closing(sqlite3.connect(old_path)) as legacy, legacy:
        legacy.execute(
            "CREATE UNIQUE INDEX legacy_bookmark ON readingposition(bookmark)"
        )
    with binding_scope("reader", "library", True, account_records=True):
        with raises(Unsupported):
            await read(ReadingPosition, "reader", "library", "book")
    with closing(sqlite3.connect(old_path)) as legacy:
        assert legacy.execute(
            "SELECT id,uid,bookmark FROM readingposition ORDER BY id"
        ).fetchall() == [(1, "book", "intro"), (2, "book2", "middle")]
    return {
        "own_role": True,
        "two_roles_persisted": True,
        "bulk_change_rolled_back": True,
        "other_actor_isolated": True,
        "other_adapter_isolated": True,
        "ordinary_read_denied": True,
        "cross_role_unique_index_denied": True,
        "unowned_model_excluded": True,
        "rowid_and_primary_key_immutable": True,
        "foreign_role_primary_key_conflict_denied": True,
        "same_owner_multi_role_read": True,
        "legacy_unique_constraint_rejected_and_rows_preserved": True,
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--worker", type=Path, required=True)
    p.add_argument("--worker-sha256", required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    assert hashlib.sha256(args.worker.read_bytes()).hexdigest() == args.worker_sha256
    sys.path.insert(0, str(args.worker.resolve()))
    with tempfile.TemporaryDirectory(dir=args.output.parent) as tmp:
        result = asyncio.run(check(Path(tmp)))
    result["worker_sha256"] = args.worker_sha256
    args.output.write_text(json.dumps(result, indent=2), encoding="utf8")
