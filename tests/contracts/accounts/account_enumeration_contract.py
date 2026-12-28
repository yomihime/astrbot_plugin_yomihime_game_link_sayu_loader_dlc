"""Compare protected inventory reads with actual fixed-core SQL queries on synthetic rows."""

import asyncio
import hashlib
import json
import logging
import random
import sqlite3
import sys
import tempfile
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace

from contracts.accounts.account_status_contract import ADMIN, check_lifecycle
from contracts.support.reference import select_reference
from contracts.mys.fixture_role_ids import PRIMARY_ROLE, SECOND_BINDING_ROLE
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


def run_case(parser):
    parser.paths("output")
    parser.add_argument("--current", action="store_true", help="use the current verified native core and SDK")
    parser.add_argument("--method", choices=sorted({method for _, method, _ in SAMPLES}))
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf8")
    sys.stderr.reconfigure(encoding="utf8")
    with tempfile.TemporaryDirectory(prefix="sayu-enumeration-") as tmp:
        work = Path(tmp)
        REFERENCE_COMMIT, REFERENCE, copy_reference = select_reference(args.current)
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


def inventory_snapshot(data):
    """Read every row of the disposable profile, including invalid credentials."""
    tables = {"bindings": "bindings", "binding_extra": "bindings", "gsuser": "users"}
    result = {"bindings": [], "users": []}
    for path in data.rglob("*.sqlite3"):
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            found = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table, key in tables.items():
                if table in found:
                    result[key].extend(map(dict, db.execute(f"SELECT rowid AS id, * FROM {table}")))
    assert all((row["user_id"], row["bot_id"]) == ADMIN for rows in result.values() for row in rows)
    return result


async def exercise_inventory(send, source, data, compact):
    from gsuid_core.utils.database.models import GsBind, GsUser

    runtime = getattr(send, "status_runtime", None)
    actor, adapter = ADMIN
    command = "gs原神配置"
    if runtime is not None:
        from plugin_bindings import binding_scope
        from plugin_enumeration import EnumerationUnavailable
        from sayu_api.dispatch import dispatch

    def scope():
        if runtime is None:
            return nullcontext()
        return binding_scope(actor, adapter, True, writable=True, uid_write=True, account_records=True)

    async def render(seq):
        # The renderer chooses one bundled background per command.
        random.seed(17)
        if runtime is None:
            parts = await send(actor, command, seq, adapter)
            return [part for part in parts if not part.get("segment", "").startswith("log_")]
        parts = await dispatch(
            command, actor_id=actor, adapter_id=adapter, conversation_kind="direct",
            conversation_id=actor, bot_self_id="fixture", message_id=str(seq),
        )
        return compact(parts, pixels=True)

    cards = []
    with scope():
        for number, expected in enumerate(((0, 0, 0), (1, 1, 1), (2, 1, 1)), 1):
            if number > 1:
                uid = PRIMARY_ROLE if number == 2 else SECOND_BINDING_ROLE
                assert await GsBind.insert_uid(actor, adapter, uid) == 0
                assert await GsUser.full_insert_data(
                    user_id=actor, bot_id=adapter, uid=uid, cookie="inert", stoken="inert",
                    status=None if number == 2 else "invalid",
                ) == 0
            if runtime is not None:
                source.update(inventory_snapshot(data))
                assert len(source["users"]) == number - 1
                try:
                    await render(number + 10)
                except EnumerationUnavailable:
                    pass
                else:
                    raise AssertionError("a private binding granted inventory access")
            with runtime.enumeration.delivery() if runtime is not None else nullcontext():
                values = (
                    len(await GsBind.get_all_uid_list_by_game(adapter)),
                    len(await GsUser.get_all_cookie()),
                    len(await GsUser.get_all_stoken()),
                )
                assert values == expected
                card, = await render(number)
                assert card["size"][0] == 850 and card["size"][1] > 850 and card["pixels"]
                cards.append(dict(counts=values, card=card))
            if runtime is not None:
                assert inventory_snapshot(data) == source
    assert len({item["card"]["pixels"] for item in cards}) == len(cards)
    return cards


def compare_inventory(native, loader, reference, spec):
    for row in check_lifecycle(native, loader, reference, spec, finished=False):
        assert len(row["inventory_cards"]) == 3
    assert loader["lifecycle"]["registry_retired"]
    assert native["inventory_cards"] == loader["inventory_cards"]
    return dict(reference=reference, snapshot=spec["snapshot_sha256"], worker_sha256=loader["worker_sha256"],
                inventory_cards=native["inventory_cards"], status="matched")
