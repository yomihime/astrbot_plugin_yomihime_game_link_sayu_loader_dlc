"""Run the original account counters and inventory cards against the same inert, isolated inventory."""

import asyncio
from contextlib import closing, nullcontext
import hashlib
import random
import sqlite3
import sys
import time

from contracts.mys.fixture_role_ids import OTHER_ROLE, PRIMARY_ROLE, SECOND_BINDING_ROLE

ADMIN = ("reader", "fixture")


def models(profile):
    if profile == "waves":
        (module,) = [m for k, m in sys.modules.items() if k.endswith(".wutheringwaves_status")]
        return module.WavesBind, module.WavesUser
    from gsuid_core.utils.database.models import GsBind, GsUser

    return GsBind, GsUser


def fixture(binding, user):
    def identity(n):
        return dict(id=n, user_id="actor-" + str(n), bot_id="left" if n <= 2 else "right")

    users = []
    for n, (status, cookie, signed, recent) in enumerate((
        (None, True, True, True), (None, True, False, False),
        ("invalid", True, True, True), (None, False, True, True),
        ("", True, False, True),
    ), 1):
        fields = dict(
            **identity(n), uid=PRIMARY_ROLE if n == 1 else OTHER_ROLE, status=status,
            cookie="fixture" if cookie else "", sign_switch="on" if signed else "off",
            stoken="inert" if signed else None,
        )
        if hasattr(user, "last_used_time"):
            fields["last_used_time"] = int(time.time()) if recent else 1
        elif n == 3:
            fields["push_switch"] = "on"
        users.append(user(**fields))
    bindings = [
        binding(**identity(1), uid=PRIMARY_ROLE + "_" + OTHER_ROLE),
        binding(**identity(2), uid=PRIMARY_ROLE),
        binding(**identity(3), uid=OTHER_ROLE),
        binding(**identity(4), **({"pgr_uid": OTHER_ROLE} if hasattr(binding, "pgr_uid") else {})),
    ]
    return bindings, users


async def exercise(profile, runtime, source):
    from PIL import Image
    from gsuid_core.status.plugin_status import plugins_status, register_status

    binding, user = models(profile)
    original = {"genshin": "GenshinUID", "waves": "XutheringWavesUID"}.get(profile)
    assert list(plugins_status) == ([original] if original else [])
    icon = Image.new("RGB", (3, 2), "orange")
    called = []

    async def retired():
        called.append("retired")

    async def count():
        called.append("count")
        return len(await binding.get_all_data())

    async def failure():
        called.append("failure")
        raise ValueError("test plugin exception")

    async def deadline():
        called.append("deadline")
        raise TimeoutError

    async def switches():
        # The SQL switch query includes invalid and cookieless rows. An
        # unknown switch name falls back to push_switch, not sign_switch.
        signed = await user.get_switch_open_list("sign_switch")
        fallback = await user.get_switch_open_list("unknown_switch")
        return ",".join(str(row.id) for row in signed) + "/" + ",".join(str(row.id) for row in fallback)

    async def distinct():
        rows = await user.get_distinct_list(user.uid)
        assert all(row._mapping[user.uid] == row[0] for row in rows)
        return len(rows)

    async def detached():
        from sqlalchemy import inspect

        records = await user.get_all_data()
        for row in records:
            state = inspect(row)
            assert state.detached and state.identity == (row.id,)
            assert not row.model_fields_set and not row.model_dump(exclude_unset=True)
        if records:
            records[0].sign_switch = "off"
            assert (await user.get_all_data())[0].sign_switch == "on"
        return len(records)

    if profile != "waves":
        register_status(icon, "user queries", {
            "switches": switches, "distinct": distinct, "detached": detached,
        })
    register_status(icon, "fixture", {"before": retired})
    register_status(icon, "fixture", {
        "count": count, "failure": failure, "deadline": deadline, "excess": retired,
    })
    observations = []
    if runtime is None:
        from gsuid_core.status.draw_status import _fetch_plugins_status
        from gsuid_core.utils.database import base_models as db
    else:
        from plugin_bindings import binding_scope
        from sayu_api.callbacks import run_callbacks
        from plugin_enumeration import EnumerationUnavailable
        from port_errors import Unsupported

        for actor, adapter, private, write in (
            ("other", ADMIN[1], True, True), (ADMIN[0], "other", True, True),
            (*ADMIN, False, True), (*ADMIN, True, False),
        ):
            with binding_scope(actor, adapter, private, writable=write):
                try:
                    with runtime.enumeration.delivery():
                        await runtime.collect_status((binding, user))
                except EnumerationUnavailable:
                    continue
                raise AssertionError("inventory was readable by an unauthorised caller")
        assert not called

    for populated in (False, True):
        bindings, users = fixture(binding, user) if populated else ([], [])
        if runtime is None:
            if populated:
                async with db.async_maker() as session:
                    session.add_all([*bindings, *users])
                    await session.commit()
            rows = await _fetch_plugins_status()
        else:
            keys = (binding.__table__.name, user.__table__.name) if profile == "waves" else ("bindings", "users")
            source.update({key: [r.model_dump() for r in records]
                           for key, records in zip(keys, (bindings, users), strict=True)})
            with binding_scope(*ADMIN, True, writable=True), runtime.enumeration.delivery():
                if populated:
                    # Real SV handlers run in a child of the admitted command.
                    collected = []

                    async def collect(_):
                        collected.append(await runtime.collect_status((binding, user)))

                    await run_callbacks([1], collect, 1)
                    rows, = collected
                else:
                    rows = await runtime.collect_status((binding, user))
                try:
                    await asyncio.create_task(runtime.collect_status((binding, user)))
                except EnumerationUnavailable:
                    pass
                else:
                    raise AssertionError("inherited status grant")
                try:
                    await runtime.collect_status((binding,))
                except (Unsupported, EnumerationUnavailable):
                    pass
                else:
                    raise AssertionError("missing user table accepted")
                if populated and profile != "waves":
                    from plugin_status_inventory import status_inventory

                    async with status_inventory(runtime, (user,)):
                        try:
                            await user.update_data_by_data({"id": 1}, {"sign_switch": "off"})
                        except Unsupported:
                            pass
                        else:
                            raise AssertionError("user snapshot accepted an update")
                    assert source["users"][0]["sign_switch"] == "on"
        assert called == ["count", "failure", "deadline"]
        called.clear()
        assert rows[-1].badges == [("count", len(bindings)), ("failure", "未知"), ("deadline", "超时")]
        if profile != "waves":
            assert rows[-2].badges == [
                ("switches", "1,3,4/3" if populated else "/"),
                ("distinct", 2 if populated else 0),
                ("detached", len(users)),
            ]
        if original:
            expected = {"waves": [3, 3, 2], "genshin": [2, 1, 1]}[profile]
            assert [value for _, value in rows[0].badges] == (expected if populated else [0, 0, 0])
        observations.append([
            dict(name=row.name, badges=row.badges,
                 icon=hashlib.sha256(row.icon.convert("RGBA").tobytes()).hexdigest())
            for row in rows
        ])
    return observations


def compare(native, loader, reference, spec):
    for data, final in ((native, "shutdown"), (loader, "PluginRuntime.stop")):
        assert data["reference"] == reference and data["commit"] == spec["commit"]
        assert data["snapshot"] == spec["snapshot_sha256"]
        life = data["lifecycle"]
        assert life["finished"][-1] == final and life["scheduler_started"] and life["scheduler_stopped"]
        assert len(data["counter_cases"]) == 2
    assert native["counter_cases"] == loader["counter_cases"]
    assert loader["lifecycle"]["registry_retired"]
    return dict(reference=reference, snapshot=spec["snapshot_sha256"], worker_sha256=loader["worker_sha256"],
                counters=native["counter_cases"], status="matched",
                native_imports=native["lifecycle"].get("import_errors", []),
                loader_imports=loader["lifecycle"]["failed_modules"])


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
    for row in (native, loader):
        assert row["reference"] == reference and row["commit"] == spec["commit"]
        assert row["snapshot"] == spec["snapshot_sha256"]
        assert row["lifecycle"]["scheduler_stopped"]
        assert len(row["inventory_cards"]) == 3
    assert loader["lifecycle"]["registry_retired"]
    assert native["inventory_cards"] == loader["inventory_cards"]
    return dict(reference=reference, snapshot=spec["snapshot_sha256"], worker_sha256=loader["worker_sha256"],
                inventory_cards=native["inventory_cards"], status="matched")
