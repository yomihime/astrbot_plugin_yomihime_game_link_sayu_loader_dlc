"""Compare protected inventory reads with actual fixed-core SQL queries on synthetic rows."""

import argparse
import asyncio
import hashlib
import json
import logging
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import ROOT, offline


SAMPLES = [
    ("bindings", "get_all_data", ()),
    ("bindings", "get_all_uid_list_by_game", ("adapter",)),
    ("bindings", "get_all_uid_list_by_game", ("other", "gs")),
    ("bindings", "get_all_uid_list_by_game", ("adapter", "sr")),
    ("bindings", "get_all_uid_list_by_game", ("absent",)),
    ("bindings", "get_all_uid_list_by_game", ("adapter", "unknown")),
    ("bindings", "get_group_all_uid", ("ROOM",)),
    ("bindings", "get_group_all_uid", ("room_2",)),
    ("bindings", "get_group_all_uid", ("%",)),
    ("bindings", "get_group_all_uid", ("",)),
    ("bindings", "get_group_all_uid", ("é",)),
    ("bindings", "get_group_all_uid", ("missing",)),
    ("bindings", "get_group_all_uid", (None,)),
    ("users", "get_all_data", ()),
    ("users", "get_all_user", ()),
    ("users", "get_all_user", (False,)),
    ("users", "get_all_cookie", ()),
    ("users", "get_all_stoken", ()),
    ("users", "get_all_error_cookie", ()),
    ("users", "get_all_push_user_list", ()),
    ("users", "get_all_sign_user_list", ()),
    ("users", "get_push_user_list", ()),
    ("users", "get_sign_user_list", ()),
    ("users", "get_push_user_list", ("sr",)),
    ("users", "get_sign_user_list", ("zzz",)),
    ("users", "get_sign_user_list", ("unknown",)),
]


async def observe(pair, samples):
    from sqlalchemy.exc import ArgumentError

    result = []
    for table, method, args in samples:
        model = pair[table]
        try:
            value = await getattr(model, method)(*args)
            if method == "get_group_all_uid":
                items = [] if value is None else [value]
            else:
                items = value
        except (ValueError, AttributeError, ArgumentError) as exc:
            result.append(
                {
                    "table": table,
                    "method": method,
                    "args": args,
                    "exception": type(exc).__name__,
                }
            )
            continue
        values = []
        for item in items:
            if isinstance(item, str):
                values.append(item)
            else:
                assert isinstance(item, model)
                values.append(
                    item.model_dump() if hasattr(item, "model_dump") else vars(item)
                )
        digest = hashlib.sha256(
            json.dumps(values, sort_keys=True, default=str).encode()
        ).hexdigest()
        result.append(
            {
                "table": table,
                "method": method,
                "args": args,
                "rows": len(items),
                "ordered_result_sha256": digest,
            }
        )
    return result


async def check_mapped_users(native_user, given):
    from sqlalchemy import inspect
    from sqlalchemy.orm import registry
    from sqlmodel import Field, SQLModel
    from plugin_bindings import GsBind, binding_scope
    from plugin_enumeration import install_enumeration

    class FixtureBase(SQLModel, registry=registry()):
        pass

    class FixtureUser(FixtureBase, table=True):
        id: int | None = Field(default=None, primary_key=True)
        user_id: str
        bot_id: str

    def state(row):
        info = inspect(row)
        return info.detached, info.identity, sorted(row.model_fields_set)

    expected = [state(row) for row in await native_user.get_all_data()]
    models = SimpleNamespace(GsBind=GsBind, GsUser=FixtureUser)
    rows = [{key: row[key] for key in ("id", "user_id", "bot_id")} for row in given]
    admin = ("admin", "test-adapter")
    authority = install_enumeration(models, admins={admin}, read_rows={"users": rows}.__getitem__)
    with binding_scope(*admin, True, writable=True), authority.delivery():
        records = await FixtureUser.get_all_data()
        assert [state(row) for row in records] == expected
        assert all(inspect(row).transient for row in authority.rows("users", native_user))
        rows[0].pop("id")
        rows[1]["id"] = None
        partial = await FixtureUser.get_all_data()
        assert all(inspect(row).transient and inspect(row).identity is None for row in partial[:2])
        assert [state(row) for row in partial[2:]] == expected[2:]


async def compare(samples):
    sys.addaudithook(offline)
    from gsuid_core.utils.database import base_models as db

    await db.init_database()
    from gsuid_core.utils.database.startup import ensure_core_database_tables
    from gsuid_core.utils.database.models import GsBind, GsUser
    from plugin_bindings import GsBind as BindingPort, binding_scope
    from plugin_mys import GsUser as AccountPort
    from plugin_enumeration import install_enumeration

    await ensure_core_database_tables()
    bindings = [
        GsBind(
            id=1,
            user_id="sample-one",
            bot_id="adapter",
            uid="first_second",
            sr_uid="rail",
        ),
        GsBind(id=2, user_id="sample-two", bot_id="adapter", uid="first", group_id="RoomA2_É"),
        GsBind(id=3, user_id="sample-one", bot_id="other", uid="third", group_id="RoomB2_é"),
        GsBind(id=4, user_id="sample-empty", bot_id="adapter"),
    ]
    users = [
        GsUser(
            id=1,
            user_id="a",
            bot_id="adapter",
            cookie="synthetic-cookie-a",
            stoken="synthetic-stoken-a",
            push_switch="on",
            sr_push_switch="on",
        ),
        GsUser(
            id=2,
            user_id="b",
            bot_id="other",
            cookie="synthetic-cookie-b",
            sign_switch="on",
            zzz_sign_switch="on",
        ),
        GsUser(
            id=3,
            user_id="c",
            bot_id="adapter",
            cookie="synthetic-cookie-a",
            stoken="synthetic-stoken-c",
        ),
        GsUser(
            id=4,
            user_id="d",
            bot_id="adapter",
            cookie="synthetic-cookie-invalid",
            status="invalid",
        ),
        GsUser(
            id=5,
            user_id="e",
            bot_id="adapter",
            cookie="",
            stoken="synthetic-stoken-alone",
        ),
    ]
    async with db.async_maker() as session:
        session.add_all([*bindings, *users])
        await session.commit()
        for record in [*bindings, *users]:
            await session.refresh(record)
    given = {
        "bindings": [r.model_dump() for r in bindings],
        "users": [r.model_dump() for r in users],
    }
    native = await observe({"bindings": GsBind, "users": GsUser}, samples)
    if ("users", "get_all_data", ()) in samples:
        await check_mapped_users(GsUser, given["users"])
    await db.engine.dispose()
    models = SimpleNamespace(GsBind=BindingPort, GsUser=AccountPort)
    authority = install_enumeration(
        models,
        admins={("admin", "test-adapter")},
        read_rows=given.__getitem__,
    )
    with (
        binding_scope("admin", "test-adapter", True, writable=True),
        authority.delivery(),
    ):
        loader = await observe({"bindings": models.GsBind, "users": models.GsUser}, samples)
    if native != loader:
        raise AssertionError(
            [(a, b) for a, b in zip(native, loader, strict=True) if a != b]
        )
    return loader


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--current", action="store_true", help="use the current verified native core and SDK")
    parser.add_argument("--method", choices=sorted({method for _, method, _ in SAMPLES}))
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf8")
    sys.stderr.reconfigure(encoding="utf8")
    with tempfile.TemporaryDirectory(prefix="sayu-enumeration-") as tmp:
        work = Path(tmp)
        if args.current:
            from contracts.support.reference import COMMIT as REFERENCE_COMMIT, REFERENCE, copy_reference
        else:
            from contracts.support.native_contract import REFERENCE_COMMIT, copy_reference

            REFERENCE = ROOT / ".sayu-local/reference"
        copy_reference(REFERENCE, work)
        sys.path[:0] = [str(work), str(ROOT / "worker")]
        try:
            cases = asyncio.run(compare([s for s in SAMPLES if not args.method or s[1] == args.method]))
        finally:
            logging.shutdown()
            sys.excepthook = sys.__excepthook__
    args.output.write_text(
        json.dumps(
            {
                "reference": REFERENCE_COMMIT,
                "worker_sha256": hashlib.sha256(
                    (ROOT / "worker/plugin_enumeration.py").read_bytes()
                ).hexdigest(),
                "cases": cases,
            },
            indent=2,
        ),
        "utf8",
    )
    print(f"Matched {len(cases)} native inventory query outcomes on synthetic rows.")
