"""Observe the unmodified inventory renderer with a complete private test profile."""

from contextlib import closing, nullcontext
import random
import sqlite3

from contracts.accounts.account_status_contract import ADMIN
from contracts.mys.fixture_role_ids import PRIMARY_ROLE, SECOND_BINDING_ROLE


def snapshot(data):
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


async def exercise(send, source, data, compact):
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
                source.update(snapshot(data))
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
                assert snapshot(data) == source
    assert len({item["card"]["pixels"] for item in cards}) == len(cards)
    return cards


def compare(native, loader, reference, spec):
    for row in (native, loader):
        assert row["reference"] == reference and row["commit"] == spec["commit"]
        assert row["snapshot"] == spec["snapshot_sha256"]
        assert row["lifecycle"]["scheduler_stopped"]
        assert len(row["inventory_cards"]) == 3
    assert loader["lifecycle"]["registry_retired"]
    assert native["inventory_cards"] == loader["inventory_cards"]
    return dict(reference=reference, snapshot=spec["snapshot_sha256"], worker_sha256=loader["worker_sha256"],
                inventory_cards=native["inventory_cards"], status="matched")
