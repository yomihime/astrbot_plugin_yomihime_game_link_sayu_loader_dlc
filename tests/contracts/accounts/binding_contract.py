"""Compare profile-local bindings with the same operations in a temporary native DB."""

import argparse
import asyncio
from contextlib import nullcontext
import hashlib
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

ACTOR = "fixture-actor"
BOT = "fixture-adapter"


async def account_input_probe():
    from gsuid_core.utils.api.mys import base_request
    from gsuid_core.utils.cookie_manager import add_ck
    from gsuid_core.utils.database import utils as db_regions

    BaseMysApi = base_request.BaseMysApi
    assert db_regions.SERVER is base_request.RECOGNIZE_SERVER
    assert db_regions.SERVER is BaseMysApi.RECOGNIZE_SERVER
    assert db_regions.SR_SERVER is base_request.SR_SERVER
    assert db_regions.ZZZ_SERVER is base_request.ZZZ_SERVER
    region_fields = {
        name: list(getattr(db_regions, name).items())
        for name in ("SERVER", "SR_SERVER", "ZZZ_SERVER")
    }

    cases = [
        "",
        "unused=value;login_ticket=transient",
        "stuid=third;account_id=second;login_uid=first",
        'login_uid="";account_id=second',
        'account_id_v2=actor;cookie_token_v2="test=value";ltoken_v2=local',
        "ltmid_v2=second;mid=first;stoken=test;custom=drop;ltoken=",
        "stoken_v2=test;cookie_token=sample;login_ticket_v2=drop",
    ]
    # Include every public field in one input, independently of the implementation.
    cases.append(
        ";".join(
            f"{key}{suffix}=test{index}"
            for index, key in enumerate(
                (
                    "login_uid",
                    "account_id",
                    "stuid",
                    "ltuid",
                    "stoken",
                    "cookie_token",
                    "login_ticket",
                    "ltoken",
                    "account_mid",
                    "ltmid",
                    "stmid",
                )
            )
            for suffix in ("", "_v2")
        )
        + ";mid=test"
    )
    cookies = []
    for text in cases:
        parsed = SimpleCookie(text)
        persist = add_ck.get_persist_cookie_data(parsed)
        cookies.append(
            [
                await add_ck.get_account_id(parsed),
                add_ck.get_cookie_value(parsed, ["mid", "ltmid_v2"]),
                list(persist.items()),
                add_ck.serialize_cookie(persist),
            ]
        )
    regions = []
    for roles in [
        (None, None, None),
        ("1", "7", None),
        ("6", "1", None),
        (None, "5", "1234567890"),
        ("", "6", None),
        ("", "", "123456789"),
        ("", None, "1234567890"),
        ("x", "6", None),
    ]:
        try:
            regions.append(add_ck.is_overseas_account(*roles))
        except ValueError as exc:
            regions.append(type(exc).__name__)
    devices = [
        (
            BaseMysApi.get_overseas_device_id(actor),
            BaseMysApi.get_overseas_device_fp(actor),
        )
        for actor in (42, "42", "0042", "", "测试")
    ]
    return {
        "cookies": cookies,
        "regions": regions,
        "region_fields": region_fields,
        "devices": devices,
    }


async def account_status_cards():
    from gsuid_core.utils.cookie_manager.add_ck import draw_add_ck_pic, _deal_ck_to_pic
    from gsuid_core.utils.image.image_tools import get_status_icon, get_v4_bg

    def pixels(img):
        with img:
            return (img.size, img.mode, hashlib.sha256(img.tobytes()).hexdigest())

    backgrounds = [
        pixels(get_v4_bg(96, 64, dark, blur))
        for dark in (False, True)
        for blur in (False, True)
    ]
    icons = [pixels(get_status_icon(value)) for value in (False, True, -1)]
    cards = []
    # Synthetic status messages only. Each item exercises the actual renderer
    # and encoder from this runtime, including the exact 27-character boundary.
    for message in (
        "",
        "请先绑定游戏角色",
        "甲" * 27 + "\n" + "乙" * 26,
        "甲" * 26 + "\n" + "乙" * 27 + "\n第三行",
        "添加Cookies成功\n合成说明",
        "添加Stoken成功\n合成说明\n添加Cookies成功",
    ):
        img, count = await draw_add_ck_pic(message)
        encoded, encoded_count = await _deal_ck_to_pic(message)
        assert count == encoded_count == message.count("成功")
        cards.append((pixels(img), count, hashlib.sha256(encoded).hexdigest()))
    return {"backgrounds": backgrounds, "icons": icons, "cards": cards}


async def enrollment_without_exchange(inputs):
    from gsuid_core.utils.cookie_manager.add_ck import deal_ck

    receipt = []
    for value in inputs:
        text, status = await deal_ck(BOT, value, ACTOR, "TEXT")
        card, picture_status = await deal_ck(BOT, value, ACTOR)
        assert status == picture_status == 0
        assert "fixture-enroll" not in text
        receipt.append((text, status, hashlib.sha256(card).hexdigest()))
    return receipt


async def denied(operation):
    try:
        await operation
    except NotImplementedError:
        return
    raise AssertionError("binding operation exceeded its delivery grant")


async def binding_list_probe(mode, phase, model):
    from sqlalchemy import inspect

    owner, other = "list-owner", "list-other"
    second_adapter = "list-second-adapter"

    def scope(actor, adapter, **options):
        if mode == "native":
            return nullcontext()
        from plugin_bindings import binding_scope

        return binding_scope(actor, adapter, True, **options)

    if phase == "write":
        with scope(owner, BOT):
            assert await model.select_data_list(owner, BOT) is None
        for actor, adapter, uid in (
            (owner, BOT, "000090001"),
            (owner, second_adapter, "000090002"),
            (other, BOT, "000090003"),
        ):
            with scope(actor, adapter, uid_write=True):
                assert await model.insert_uid(actor, adapter, uid) == 0
    observations = []
    for actor, adapter in ((owner, BOT), (owner, second_adapter), (other, BOT)):
        with scope(actor, adapter):
            rows = await model.select_data_list(actor, adapter)
            assert isinstance(rows, list) and len(rows) == 1
            row = rows[0]
            assert isinstance(row, model) and inspect(row).detached
            single = await model.select_data(actor, adapter)
            original = row.model_dump()
            assert original == single.model_dump()
            observations.append(original)
            row.uid = "detached-only"
            assert (await model.select_data_list(actor, adapter))[0].model_dump() == original

    with scope(owner, BOT):
        rows = await model.select_data_list(owner)
        observed_adapters = sorted(row.bot_id for row in rows)
        expected = [BOT, second_adapter] if mode == "native" else [BOT]
        assert observed_adapters == sorted(expected)
        if mode == "loader":
            for operation in (
                model.select_data_list(other, BOT),
                model.select_data_list(other),
                model.select_data_list(owner, second_adapter),
                asyncio.create_task(model.select_data_list(owner, BOT)),
            ):
                await denied(operation)
            delayed = model.select_data_list(owner)
    if mode == "loader":
        await denied(delayed)
        with scope(owner, BOT, uid_read=False):
            await denied(model.select_data_list(owner))
    return observations, observed_adapters


async def binding_fields_probe(mode, phase, model):
    actor = "account-field-owner"
    adapter = "account-field-adapter"
    other = "account-field-other"
    columns = ("uid", "sr_uid", "bb_uid", "bbb_uid", "zzz_uid", "wd_uid", "mys_id")
    fields = dict(zip(columns, ("0001_0002", "0003", None, "", "0004", "0005", "0006"), strict=True))

    def scope(owner, bot):
        if mode == "native":
            return nullcontext()
        from plugin_bindings import binding_scope

        return binding_scope(owner, bot, True, uid_write=True, account_records=True)

    if phase == "write":
        with scope(actor, adapter):
            assert await model.update_data(actor, adapter, **fields) == 0
            assert await model.select_data(actor, adapter) is None
            assert await model.insert_uid(actor, adapter, "0000") == 0
            assert await model.update_data(actor, adapter, **fields) == 0
        for owner, bot in ((other, adapter), (actor, "second-adapter")):
            with scope(owner, bot):
                assert await model.insert_uid(owner, bot, "0007") == 0
                assert await model.update_data(owner, bot, mys_id="0008") == 0

    with scope(actor, adapter):
        row = await model.select_data(actor, adapter)
        saved = row.model_dump()
        assert {k: saved[k] for k in columns} == fields
        assert await model.get_uid_list_by_game(actor, adapter) == ["0001", "0002"]
        if phase == "reopen":
            assert await model.update_data(actor, adapter, mys_id=None, uid="0002_0001") == 0
            changed = (await model.select_data(actor, adapter)).model_dump()
            assert changed == {**saved, "mys_id": None, "uid": "0002_0001"}
    for owner, bot in ((other, adapter), (actor, "second-adapter")):
        with scope(owner, bot):
            row = await model.select_data(owner, bot)
            assert (row.uid, row.mys_id) == ("0007", "0008")

    duplicate = "multiple-binding-rows"
    with scope(duplicate, adapter):
        if phase == "write":
            for value in ("0009", "0010"):
                assert await model.insert_data(duplicate, adapter, group_id=None, uid=value) == 0
            assert await model.update_data(duplicate, adapter, mys_id="0011") == 0
            assert await model.full_insert_data(user_id=duplicate, bot_id=adapter,
                                               uid="0012", mys_id="0013") == 0
        rows = await model.select_data_list(duplicate, adapter)
        inventory = [(r.id, r.uid, r.mys_id) for r in rows]
        assert [(r.uid, r.mys_id) for r in rows] == [
            ("0009", "0011"), ("0010", "0011"), ("0012", "0013")
        ]
        query = {"user_id": duplicate, "bot_id": adapter, "mys_id": "0011"}
        assert [r.id for r in await model.select_rows(True, **query)] == [r.id for r in rows[:2]]
        assert (await model.base_select_data(**query)).id == rows[0].id
        assert await model.data_exist(**query, id=rows[1].id)
        assert not await model.data_exist(**query, id=rows[2].id)
        owner = {"user_id": duplicate, "bot_id": adapter}
        if phase == "write":
            assert await model.update_data_by_data(query, {"sr_uid": "0088"}) == 0
            second = {**owner, "id": rows[1].id}
            absent = {**owner, "uid": "absent"}
            assert await model.update_data_by_data(second, {"sr_uid": None}) == 0
            assert await model.update_data_by_data(absent, {"sr_uid": "0089"}) == 0
            assert await model.update_data_by_data(query, {}) == -1
            assert await model.update_data_by_data({**owner, "sr_uid": None}, {"wd_uid": "0090"}) == 0
        projected = [(r.sr_uid, r.wd_uid) for r in await model.select_rows(**owner)]
        assert projected == [("0088", None), (None, "0090"), (None, "0090")]
        if phase == "reopen":
            # A matching account ID on the last row takes precedence over uid.
            assert await model.insert_data(duplicate, adapter, mys_id="0013", uid="0099") == 0
            assert await model.insert_uid(duplicate, adapter, "0098") == 0
            from sqlalchemy.exc import InvalidRequestError

            try:
                await model.delete_data(duplicate, adapter, uid="0099")
            except InvalidRequestError:
                pass
            else:
                raise AssertionError("delete_data removed a persisted binding")
            post = await model.select_data_list(duplicate, adapter)
            assert [(r.id, r.uid, r.mys_id) for r in post] == [
                (r.id, "0099_0098", "0013") for r in rows
            ]
            assert await model.delete_row(**owner, id=post[0].id) == 1
            assert await model.delete_row(**owner, id=post[0].id) == 0
            survivors = await model.select_data_list(duplicate, adapter)
            assert [r.model_dump() for r in survivors] == [r.model_dump() for r in post[1:]]
            assert (await model.select_data(duplicate, adapter)).id == post[1].id
            assert await model.delete_row(**owner, mys_id="0013") == 1
            assert await model.delete_row(**owner) == 0
            assert not await model.select_data_list(duplicate, adapter)
    return saved, inventory, projected


async def filtered_update_probe(mode, phase, model):
    from sqlalchemy.exc import OperationalError

    actor, adapter = "update-owner", "update-adapter"
    by = {"user_id": actor, "bot_id": adapter}
    others = ((actor, "second-platform"), ("second-owner", adapter))

    def scope(user, bot, *, uid_write=False):
        if mode == "native":
            return nullcontext()
        from plugin_bindings import binding_scope

        return binding_scope(user, bot, True, account_records=True, uid_write=uid_write)

    async def states():
        return [(row.uid, row.sr_uid) for row in await model.select_data_list(actor, adapter)]

    if phase == "write":
        with scope(actor, adapter, uid_write=True):
            assert await model.insert_uid(actor, adapter, "", is_digit=False) == -1
            assert await model.insert_uid(actor, adapter, "", is_digit=True) == -3
            assert await model.select_data(actor, adapter) is None
        for user, bot in ((actor, adapter), *others):
            with scope(user, bot):
                assert await model.insert_data(user, bot, uid="first", id=None) == 0
        with scope(actor, adapter, uid_write=True):
            assert await model.insert_data(**by, uid="second", id=None) == 0
            assert len({r.id for r in await model.select_data_list(actor, adapter) if r.id is not None}) == 2
            for value in ("", None, ""):
                assert await model.update_data(actor, adapter, group_id=value) == 0
                assert [row.group_id for row in await model.select_data_list(actor, adapter)] == [value, value]
            assert await model.update_data_by_data(by, {}) == -1
            assert await model.update_data_by_data(by, by) == 0
            assert await model.update_data_by_xx(by, **by) == 0
            assert await model.update_data_by_xx({**by, "sr_uid": None}, **by, sr_uid="both") == 0
            assert await states() == [("first", "both"), ("second", "both")]
            assert await model.update_data_by_data(
                {**by, "uid": "second"}, {**by, "sr_uid": None}
            ) == 0
            assert await model.update_data_by_xx(by, user_id=actor) == 0
            assert await model.update_data_by_data({**by, "uid": "missing"}, {"bot_id": adapter}) == 0
            assert await model.update_data_by_xx({**by, "uid": "missing"}, sr_uid="unused") == 0
            try:
                await model.update_data_by_xx(by)
            except OperationalError:
                pass
            else:
                raise AssertionError("native SQLite rejects an empty SET clause")

    with scope(actor, adapter):
        expected = [("first", "both"), ("second", None)]
        assert await states() == expected
        assert [row.group_id for row in await model.select_data_list(actor, adapter)] == ["", ""]
        if mode == "loader":
            async def denied(call):
                try:
                    await call
                except NotImplementedError:
                    return
                raise AssertionError("update escaped its owner scope")

            for target in (
                {},
                {"bot_id": adapter},
                {"user_id": actor},
                {"user_id": others[1][0], "bot_id": adapter},
                {"user_id": actor, "bot_id": others[0][1]},
            ):
                await denied(model.update_data_by_xx(target, sr_uid="denied"))
                await denied(model.update_data_by_xx(target, **by, sr_uid="denied"))
                await denied(model.update_data_by_data(target, by))
            for changed in (
                {"user_id": "second-owner"}, {"bot_id": "second-platform"},
                {"user_id": None}, {"bot_id": None}, {**by, "group_id": "other-room"},
            ):
                await denied(model.update_data_by_xx(by, **changed, sr_uid="denied"))
                await denied(model.update_data_by_data(by, {**changed, "sr_uid": "denied"}))
            await denied(model.update_data_by_uid_without_bot_id("first", **by))
            await denied(model.insert_data(actor, adapter, id=None, uid="first", sr_uid="denied"))
            for bad_id in (False, 10, "10"):
                await denied(model.insert_data(actor, adapter, id=bad_id, uid="third"))
            await denied(model.update_data(actor, adapter, group_id=None))
            try:
                await model.update_data_by_xx(by, group_id="other-room")
            except NotImplementedError:
                pass
            else:
                raise AssertionError("account grant modified a group association")
            assert await states() == expected
    for user, bot in others:
        with scope(user, bot):
            row = await model.select_data(user, bot)
            assert row.sr_uid is None and row.group_id is None
    return {"owner_rows": len(expected), "unmodified_neighbors": len(others)}


async def uid_insert_group_probe(mode, phase, model):
    actor, adapter = "uid-group-owner", "uid-group-adapter"

    def scope(*, actor_id=actor, adapter_id=adapter, group_write=False, uid_write=True):
        if mode == "native":
            return nullcontext()
        from plugin_bindings import binding_scope

        return binding_scope(actor_id, adapter_id, True, writable=group_write, uid_write=uid_write)

    if phase == "write":
        with scope():
            assert await model.insert_uid(actor, adapter, "1", "unused", lenth_limit=2) == -1
            assert await model.insert_uid(actor, adapter, "xx", "unused") == -3
            assert await model.select_data(actor, adapter) is None
            if mode == "loader":
                try:
                    await model.insert_uid(actor, adapter, "11", "new-group")
                except NotImplementedError:
                    pass
                else:
                    raise AssertionError("a UID grant created a group association")
                assert await model.select_data(actor, adapter) is None
        with scope(group_write=True):
            assert await model.insert_uid(actor, adapter, "11", "original-group") == 0
        with scope():
            assert await model.insert_uid(actor, adapter, "22", "unused") == 0
            assert await model.insert_uid(actor, adapter, "22", "unused") == -2
            assert await model.insert_uid(actor, adapter, "33", "unused", game_name="sr") == 0
    if mode == "loader":
        for options in ({"actor_id": "other"}, {"adapter_id": "elsewhere"}, {"uid_write": False}):
            with scope(**options):
                try:
                    await model.insert_uid(actor, adapter, "44", "unused")
                except NotImplementedError:
                    pass
                else:
                    raise AssertionError("a mismatched or read-only grant changed the binding")
    with scope():
        row = await model.select_data(actor, adapter)
        assert (row.uid, row.sr_uid, row.group_id) == ("11_22", "33", "original-group")
        return [row.id, row.uid, row.sr_uid, row.group_id]


async def binding_edges_probe(mode, phase, model):
    import sqlite3
    from sqlalchemy.exc import OperationalError

    owner, bot = "uid-list-edges", "edge-adapter"
    if mode == "loader":
        from plugin_bindings import binding_scope

        lease = binding_scope(owner, bot, True, writable=True, account_records=True)
    else:
        lease = nullcontext()
    result = {"columns": [], "errors": [], "mutations": []}
    async def observe_empty_update(method):
        before = [r.model_dump() for r in await model.select_data_list(owner, bot) or []]
        try:
            await method(owner, bot)
        except OperationalError as exc:
            assert type(exc.orig) is sqlite3.OperationalError
            assert exc.orig.sqlite_errorcode == sqlite3.SQLITE_ERROR
            assert str(exc.orig) == 'near "WHERE": syntax error'
            result.setdefault("empty_fields", []).append([
                method.__name__, len(before), type(exc).__name__, type(exc.orig).__module__,
                type(exc.orig).__name__, exc.orig.sqlite_errorcode, str(exc.orig),
            ])
        else:
            raise AssertionError("empty update did not raise the SQLite syntax error")
        assert before == [r.model_dump() for r in await model.select_data_list(owner, bot) or []]

    with lease:
        for name in (None, "", "gs", "sr", "bb", "bbb", "wd", "zzz", "insert"):
            result["columns"].append([name, model.get_gameid_name(name)])
        for name in ("account", "sr_uid", "SR"):
            try:
                model.get_gameid_name(name)
            except ValueError as exc:
                result["errors"].append([name, str(exc)])
            else:
                raise AssertionError(name)
        if phase == "write":
            assert await model.update_data(owner, bot, group_id="group") == 0
            assert await model.get_uid_list_by_game(owner, bot, "account") is None
            assert await model.switch_uid_by_game(owner, bot, game_name="account") == -1
            assert await model.delete_uid(owner, bot, "1", "account") == -1
            assert await model.insert_uid(owner, bot, "", lenth_limit=3, game_name="account") == -1
            assert await model.select_data(owner, bot) is None
            await observe_empty_update(model.update_data)
            assert await model.insert_data(owner, bot) == 0
            assert await model.insert_uid(owner, bot, "1") == 0
        await observe_empty_update(model.update_data)
        await observe_empty_update(model.insert_data)
        for raw, action, argument, status, stored in (
            ("__", "switch", None, -1, "__"),
            ("_1__1_2_", "insert", "1", -2, "_1__1_2_"),
            ("_1__1_2_", "delete", "", -1, "_1__1_2_"),
            ("_1__1_2_", "switch", "1", 0, "1_1_2"),
            ("_1__1_2_", "switch", "", 0, "1_2_1"),
            ("_1_", "delete", "1", 0, None),
            ("__", "insert", "2", 0, "2"),
        ):
            await model.update_data(owner, bot, uid=raw)
            assert await model.get_uid_list_by_game(owner, bot, "insert") is None
            operation = {"switch": model.switch_uid_by_game, "delete": model.delete_uid,
                         "insert": model.insert_uid}[action]
            actual = await operation(owner, bot, argument)
            row = await model.select_data(owner, bot)
            assert (actual, row.uid) == (status, stored)
            result["mutations"].append([actual, row.uid])
    return result


def binding_type_probe(row):
    from gsuid_core.utils.database import base_models, models
    from sqlalchemy import inspect

    model = models.GsBind
    names = ("Bind", "BaseModel", "BaseBotIDModel", "BaseIDModel")
    bases = tuple(getattr(base_models, name) for name in names)
    assert tuple(getattr(models, name) for name in names) == bases
    assert tuple(cls for cls in model.__mro__ if cls in bases) == bases
    assert all(issubclass(model, base) and isinstance(row, base) for base in bases)
    assert type(row) is model and inspect(row).mapper is inspect(model)
    return [model.__module__, model.__qualname__, inspect(model).local_table.name, *names]


async def batch_probe(mode, phase, model, expect_unavailable):
    from sqlalchemy import inspect
    from sqlalchemy.exc import InvalidRequestError
    from sqlalchemy.orm.exc import StaleDataError, UnmappedInstanceError

    user, bot = "fixture-batch-owner", "fixture-batch-adapter"
    if mode == "loader":
        from plugin_bindings import binding_scope

    def scope(**kw):
        return binding_scope(user, bot, True, **kw) if mode == "loader" else nullcontext()

    def new(uid):
        return model(user_id=user, bot_id=bot, uid=uid)

    async def snapshot():
        return [(r.id, r.uid, r.group_id) for r in (await model.select_data_list(user, bot) or [])]

    with scope(account_records=True):
        if mode == "loader" and expect_unavailable:
            try:
                await model.batch_insert_data([new("legacy")])
            except NotImplementedError:
                assert not await snapshot()
                return {"status": "unavailable", "count": 0}
            raise AssertionError("the selected worker provides batch inserts")
        if phase == "write":
            assert await model.batch_insert_data([]) is None
            rows = [new(str(i)) for i in range(401)]
            assert await model.batch_insert_data(iter([rows[0], *rows])) is None
            assert all(inspect(row).detached and not inspect(row).modified for row in rows)
            assert rows[0].group_id is None and not inspect(rows[0]).expired_attributes
            assert inspect(rows[0]).unloaded == {"group_id"}
            assert len(set(row.id for row in rows)) == 401
            assert [row.id for row in rows] == [i for i, _, _ in await snapshot()]
            assert all(row.model_fields_set == {"user_id", "bot_id", "uid"} for row in rows)
            rows[0].uid = "updated"
            assert await model.batch_insert_data([rows[0], rows[-1], rows[0]]) is None
            assert not inspect(rows[0]).modified
            # Different Python objects representing the same database row conflict.
            other = await model.select_data(user, bot)
            try:
                await model.batch_insert_data([rows[0], other])
            except InvalidRequestError:
                assert not inspect(rows[0]).expired_attributes and not inspect(other).expired_attributes
            else:
                raise AssertionError("expected ORM identity collision")
            more = [new("retained") for _ in range(400)]
            rolled_back = new("rolled back")
            try:
                await model.batch_insert_data([*more, rolled_back, object()])
            except UnmappedInstanceError:
                pass
            else:
                raise AssertionError("expected unmapped object rejection")
            assert all(inspect(row).detached for row in more)
            assert inspect(rolled_back).transient and rolled_back.id is None
            disappeared = rows[-1]
            assert await model.delete_row(user_id=user, bot_id=bot, id=disappeared.id) == 1
            disappeared.uid = "missing"
            try:
                await model.batch_insert_data([disappeared])
            except StaleDataError:
                state = inspect(disappeared)
                assert state.detached and not state.modified
                assert state.expired_attributes == set(model.__table__.columns.keys())
            else:
                raise AssertionError("expected deleted binding to remain absent")
        before = await snapshot()
        assert len(before) == 800 and before[0][1] == "updated" and before[-1][1] == "retained"
        if mode == "loader":
            bad_actor = model(user_id="other-owner", bot_id=bot)
            bad_adapter = model(user_id=user, bot_id="other-adapter")
            for item in (bad_actor, bad_adapter, model(user_id=user, bot_id=bot, group_id="foreign"),
                         model(user_id=user, bot_id=bot, id=1)):
                first = new("rolled back")
                try:
                    await model.batch_insert_data([first, item])
                except NotImplementedError:
                    pass
                else:
                    raise AssertionError("batch exceeded invocation authority")
                assert inspect(first).transient and first.id is None
            for limited in ({}, {"uid_write": True}, {"writable": True}):
                with scope(**limited):
                    try:
                        await model.batch_insert_data([new("no account grant")])
                    except NotImplementedError:
                        pass
                    else:
                        raise AssertionError("batch accepted without private account authority")
            from gsuid_core.utils.database import base_models

            with scope(writable=True, account_records=True):
                async with base_models.engine.begin():
                    try:
                        await model.batch_insert_data([new("cannot join the outer transaction")])
                    except NotImplementedError as exc:
                        assert "cannot join" in str(exc)
                    else:
                        raise AssertionError("binding batch committed outside the outer transaction")
            # Changing a public model attribute cannot redirect its private DB.
            real_path = model.path
            unused_path = Path.cwd() / "unrelated-profile.sqlite3"
            try:
                model.path = unused_path
                row = await model.select_data(user, bot)
                await model.batch_insert_data([row])
                assert not unused_path.exists()
            finally:
                model.path = real_path
            try:
                await asyncio.create_task(model.batch_insert_data([new("other task")]))
            except NotImplementedError:
                pass
            else:
                raise AssertionError("batch accepted a copied invocation")
            assert before == await snapshot()
        return {"count": len(before), "rows_sha256": hashlib.sha256(json.dumps(before).encode()).hexdigest()}


async def binding_storage_probe(runtime, model):
    from gsuid_core.utils.database import base_models
    from port_errors import Unsupported
    from sqlalchemy import delete, insert, select, update
    from sqlalchemy.exc import OperationalError

    assert model.__table__ not in runtime.orm.tables()
    assert model not in runtime.orm.bindings
    snapshot = (await model.select_data(ACTOR, BOT)).model_dump()
    for method in (
        model.batch_insert_data_with_update([model(user_id="another-fixture-actor", bot_id=BOT)], ["uid"], ["id"]),
        model.get_distinct_list(model.uid),
        model.update_data_by_uid_without_bot_id(snapshot["uid"], group_id="overwritten"),
        model.delete_row(user_id=ACTOR),
        model.delete_row(bot_id=BOT),
        model.update_data_by_data({"user_id": ACTOR}, {"uid": "0001"}),
        model.get_all_data(),
    ):
        try:
            await method
        except NotImplementedError:
            pass
        else:
            raise AssertionError("a global binding method acquired private storage")
    statements = (
        select(model),
        insert(model).values(user_id=ACTOR, bot_id=BOT),
        update(model).values(group_id="overwritten"),
        delete(model),
    )
    for statement in statements:
        try:
            async with base_models.engine.begin() as connection:
                await connection.execute(statement)
        except OperationalError as exc:
            assert "no such table: gsbind" in str(exc.orig)
        except Unsupported as exc:
            assert "outside the plugin database grant" in str(exc)
        else:
            raise AssertionError("a direct ORM session acquired private storage")
    assert (await model.select_data(ACTOR, BOT)).model_dump() == snapshot


def role_scope(mode, actor, adapter):
    if mode == "native":
        return nullcontext()
    from plugin_bindings import binding_scope

    return binding_scope(actor, adapter, True, account_records=True)


async def role_update_probe(mode, phase, model):
    from sqlalchemy.exc import OperationalError

    owners = [("role-owner", "x"), ("role-other", "x"), ("role-owner", "y")]
    if phase == "write":
        for actor, adapter in owners:
            with role_scope(mode, actor, adapter):
                await model.full_insert_data(
                    user_id=actor, bot_id=adapter, uid="301", sr_uid="401"
                )
        actor, adapter = owners[0]
        with role_scope(mode, actor, adapter):
            await model.full_insert_data(
                user_id=actor, bot_id=adapter, uid="302", sr_uid="401"
            )
            update = model.update_data_by_uid_without_bot_id
            assert await update("401", "sr", zzz_uid="501") == 0
            assert await update("301", "gs", wd_uid="601") == 0
            assert await update("missing", bb_uid="unused") == 0
            try:
                await update("401", "sr")
            except OperationalError:
                pass
            else:
                raise AssertionError("empty SET must fail")
            if mode == "loader":
                from plugin_bindings import binding_scope

                for kwargs in ({"group_id": "other-room"}, {"user_id": "someone-else"}):
                    await denied(update("401", "sr", **kwargs))
                for role in (None, ""):
                    await denied(update(role, "sr", sr_uid="unscoped"))
                with binding_scope(actor, adapter, True, uid_write=True):
                    await denied(update("401", "sr", sr_uid="unscoped"))
                await denied(
                    asyncio.create_task(update("401", "sr", sr_uid="unscoped"))
                )

    observations = []
    for position, (actor, adapter) in enumerate(owners):
        with role_scope(mode, actor, adapter):
            rows = await model.select_data_list(actor, adapter)
            observed = [(r.uid, r.zzz_uid, r.wd_uid, r.bb_uid) for r in rows]
            if position == 0:
                expected = [("301", "501", "601", None), ("302", "501", None, None)]
            elif mode == "native":
                expected = [("301", "501", "601", None)]
            else:
                expected = [("301", None, None, None)]
            assert observed == expected
            observations.append(observed)
    return observations


async def role_upsert_probe(mode, phase, model):
    from sqlalchemy.exc import IntegrityError, OperationalError

    actor, adapter = "upsert-owner", "platform"
    upsert = model.update_data_by_uid
    # Use a separate owner pair so this case cannot seed the ordinary match tests.
    collision_actor = "adapter-only-owner"
    if phase == "write":
        with role_scope(mode, collision_actor, "other-platform"):
            await model.full_insert_data(user_id=collision_actor, bot_id="other-platform", sr_uid="adapter-only")
        with role_scope(mode, collision_actor, adapter):
            assert await upsert("adapter-only", adapter, "sr", user_id=collision_actor, bb_uid="written") == 0
    with role_scope(mode, collision_actor, adapter):
        local = await model.select_data_list(collision_actor, adapter)
        local_roles = [(r.sr_uid, r.bb_uid) for r in local or ()]
        assert local_roles == ([] if mode == "native" else [("adapter-only", "written")])
    with role_scope(mode, collision_actor, "other-platform"):
        foreign = await model.select_data_list(collision_actor, "other-platform")
        assert [(r.sr_uid, r.bb_uid) for r in foreign] == [("adapter-only", None)]
    if phase == "write":
        with role_scope(mode, actor, adapter):
            # Missing role inserts. On insert the selector takes precedence over
            # a conflicting value supplied for the same game column.
            assert (
                await upsert(
                    "701",
                    adapter,
                    "sr",
                    user_id=actor,
                    sr_uid="ignored",
                    id=None,
                )
                == 0
            )
            assert await model.update_data_by_xx(
                {"user_id": actor, "bot_id": adapter, "sr_uid": "701"}, uid="801"
            ) == 0
            assert await upsert("802", adapter, "gs", user_id=actor, sr_uid="702") == 0
            assert await upsert("701", adapter, "sr", user_id=actor) == 0
            assert await upsert("801", None, "gs", zzz_uid="901") == 0
            await model.full_insert_data(
                user_id=actor, bot_id=adapter, uid="803", sr_uid="701"
            )
        for who, bot in (("upsert-other", adapter), (actor, "platform-two")):
            with role_scope(mode, who, bot):
                await model.full_insert_data(
                    user_id=who, bot_id=bot, uid="804", sr_uid="701"
                )
        with role_scope(mode, actor, adapter):
            assert await upsert("701", adapter, "sr", bb_uid="matched-adapter") == 0
            assert await upsert("701", game_name="sr", wd_uid="no-adapter") == 0
            try:
                await upsert("701", adapter, "sr")
            except OperationalError:
                pass
            else:
                raise AssertionError("matched role with empty SET must fail")
            for opts in ({"bot_id": adapter}, {"user_id": actor}):
                try:
                    await upsert("missing", game_name="sr", **opts)
                except IntegrityError if mode == "native" else NotImplementedError:
                    pass
                else:
                    raise AssertionError(
                        "insert without both identity fields succeeded"
                    )
            if mode == "loader":
                await denied(upsert("701", "platform-two", "sr", wd_uid="denied"))
                await denied(upsert("701", adapter, "sr", user_id="upsert-other"))
                await denied(upsert("701", adapter, "sr", group_id="another-group"))
                await denied(
                    asyncio.create_task(upsert("701", adapter, "sr", zzz_uid="denied"))
                )
    observed = []
    for i, (who, bot) in enumerate(
        ((actor, adapter), ("upsert-other", adapter), (actor, "platform-two"))
    ):
        with role_scope(mode, who, bot):
            rows = await model.select_data_list(who, bot)
            values = [(r.uid, r.sr_uid, r.zzz_uid, r.bb_uid, r.wd_uid) for r in rows]
            if i == 0:
                expected = [
                    ("801", "701", "901", "matched-adapter", "no-adapter"),
                    ("802", "702", None, None, None),
                    ("803", "701", None, "matched-adapter", "no-adapter"),
                ]
            else:
                expected = [
                    (
                        "804",
                        "701",
                        None,
                        "matched-adapter" if mode == "native" and i == 1 else None,
                        "no-adapter" if mode == "native" else None,
                    )
                ]
            assert values == expected, (i, mode, phase)
            observed.append(values)
    return [*observed, local_roles]


async def distinct_bindings(mode, phase, model):
    from gsuid_core.utils.database import models
    from sqlalchemy.engine import Row

    groups = ((ACTOR, BOT), ("second-actor", BOT), (ACTOR, "second-adapter"))
    fields = (("Zulu", ""), ("alpha", None), ("Zulu", "rail"))
    snapshot = []
    for (actor, adapter), (uid, rail) in zip(groups, fields, strict=True):
        if mode == "loader":
            from plugin_bindings import binding_scope

            scope = binding_scope(actor, adapter, True, writable=True, account_records=True)
        else:
            scope = nullcontext()
        with scope:
            if phase == "write":
                await model.full_insert_data(user_id=actor, bot_id=adapter, uid=uid, sr_uid=rail)
            snapshot.append((await model.select_data(actor, adapter)).model_dump())

    async def read():
        result = {}
        for key in ("id", "uid", "sr_uid", "bot_id", "group_id"):
            column = getattr(model, key)
            rows = await model.get_distinct_list(column)
            for row in rows:
                assert isinstance(row, Row) and len(row) == 1
                assert list(row._mapping.keys()) == [key]
                assert row[0] == getattr(row, key) == row._mapping[column]
            result[key] = [row[0] for row in rows]
        return result

    if mode == "native":
        return await read()

    from plugin_enumeration import EnumerationUnavailable, install_enumeration

    def inventory(table):
        assert table == "bindings"
        return list(reversed(snapshot))

    authority = install_enumeration(models, admins={(ACTOR, BOT)}, read_rows=inventory)
    with binding_scope(ACTOR, BOT, True, writable=True):
        with authority.delivery():
            result = await read()
            try:
                await model.get_distinct_list(models.GsUser.uid)
            except EnumerationUnavailable:
                pass
            else:
                raise AssertionError("binding grant accepted a column from an account table")
            snapshot.clear()
            assert await model.get_distinct_list(model.uid) == []
        try:
            await model.get_distinct_list(model.uid)
        except EnumerationUnavailable:
            pass
        else:
            raise AssertionError("binding inventory remained readable after the grant ended")
    return result


async def probe(mode, phase, worker, expect_batch_unavailable=False, role_updates=False, role_upserts=False, only_role_upserts=False, only_distinct=False, only_filtered_updates=False):
    from contracts.support.native_contract import offline

    sys.addaudithook(offline)
    if mode == "loader":
        sys.path.insert(0, str(worker))
        from plugin_bindings import binding_scope
        from plugin_runtime import PluginRuntime
        import sayu_compat

        data = Path.cwd() / "data"
        data.mkdir(exist_ok=True)
        sayu_compat.install("Example", "ex", data, source_root=Path.cwd())
        runtime = PluginRuntime(data)
        runtime.install(Path.cwd(), "Example")
        from service_settings import management_scope

        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
        scope = binding_scope(ACTOR, BOT, True, writable=True, account_records=True)
    else:
        sys.path.insert(0, str(Path.cwd()))
        from gsuid_core.utils.database import base_models
        from gsuid_core.utils.database.models import GsBind

        await base_models.init_database()
        async with base_models.engine.begin() as connection:
            await connection.run_sync(GsBind.__table__.create, checkfirst=True)
        scope = nullcontext()
    from gsuid_core.utils.database.models import GsBind
    if only_filtered_updates:
        return {"filtered_update": await filtered_update_probe(mode, phase, GsBind)}
    if only_distinct:
        return {"distinct": await distinct_bindings(mode, phase, GsBind)}
    if only_role_upserts:
        return {"role_upsert": await role_upsert_probe(mode, phase, GsBind)}
    from gsuid_core.utils.database.api import get_uid
    from gsuid_core.utils.cookie_manager.add_ck import get_all_bind_uid

    result = {}
    with scope:
        result["account_input"] = await account_input_probe()
        result["roles_before"] = await get_all_bind_uid(BOT, ACTOR)
        if phase == "write":
            result["status_cards"] = await account_status_cards()
            result["no_binding_intake"] = await enrollment_without_exchange(
                ["account_id=42;cookie_token=fixture-enroll"]
            )
            result["insert"] = [
                await GsBind.insert_uid(ACTOR, BOT, value, "room", 9)
                for value in ["0", "notnumber", "000000001", "000000002", "000000001"]
            ]
            result["sr"] = await GsBind.insert_uid(
                ACTOR, BOT, "000000003", "room", 9, game_name="sr"
            )
            for game, uid in (("zzz", "000000005"), ("bbb", "000000006")):
                await GsBind.insert_uid(ACTOR, BOT, uid, "room", 9, game_name=game)
            result["invalid_intake"] = await enrollment_without_exchange([
                "other=fixture-enroll",
                "stoken=fixture-enroll",
                "login_ticket=fixture-enroll",
                "cookie_token=fixture-enroll",
                "account_id=42;stoken=v2_fixture-enroll",
            ])
            result["switch_missing"] = await GsBind.switch_uid_by_game(
                ACTOR, BOT, "000000004"
            )
            result["rotate"] = await GsBind.switch_uid_by_game(ACTOR, BOT)
            result["set_group"] = await GsBind.update_data(
                ACTOR, BOT, group_id="room2_room3"
            )
        else:
            result["delete_missing"] = await GsBind.delete_uid(ACTOR, BOT, "000000004")
            result["delete"] = await GsBind.delete_uid(ACTOR, BOT, "000000001")
            result["switch_last"] = await GsBind.switch_uid_by_game(ACTOR, BOT)
        result["roles_after"] = await get_all_bind_uid(BOT, ACTOR)
        result["list"] = await GsBind.get_uid_list_by_game(ACTOR, BOT)
        result["sr_value"] = await GsBind.get_uid_by_game(ACTOR, BOT, "sr")
        result["group"] = (await GsBind.select_data(ACTOR, BOT)).group_id
        result["implicit_adapter"] = (await GsBind.select_data(ACTOR)).group_id
        row = await GsBind.select_data(ACTOR, BOT)
        assert isinstance(row, GsBind)
        result["public_model"] = binding_type_probe(row)
        if mode == "loader":
            await binding_storage_probe(runtime, GsBind)
        result["materialized_row"] = row.model_dump()
        result["explicit_fields"] = sorted(row.model_fields_set)
        assert json.loads(row.model_dump_json()) == result["materialized_row"]
        from sqlalchemy import inspect

        result["detached"] = inspect(row).detached
        result["row_identity"] = list(inspect(row).identity)
        result["table_columns"] = list(GsBind.__table__.columns.keys())
        result["constructed_empty"] = GsBind().model_dump()
        row.group_id = "local change"
        assert (await GsBind.select_data(ACTOR, BOT)).group_id == result["group"]
        result["exists"] = await GsBind.bind_exists(ACTOR, BOT)
        result["first_group"] = await GsBind.get_bind_group(ACTOR, BOT)
        result["groups"] = await GsBind.get_bind_group_list(ACTOR, BOT)
        event = SimpleNamespace(text="", user_id=ACTOR, at=None, bot_id=BOT)
        result["stored"] = await get_uid(None, event, GsBind, None, True)
        event.text = "input 000000007"
        result["explicit"] = await get_uid(None, event, GsBind, None, True)
    if mode == "loader":
        with binding_scope(ACTOR, BOT, True):
            await GsBind.get_uid_by_game(ACTOR, BOT)
            try:
                await GsBind.delete_uid(ACTOR, BOT, "000000002")
            except NotImplementedError:
                pass
            else:
                raise AssertionError("read-only route permitted a UID mutation")
        for private, actor, adapter in [
            (False, ACTOR, BOT),
            (True, "other", BOT),
            (True, ACTOR, "other"),
            (True, "", BOT),
        ]:
            with binding_scope(actor, adapter, private):
                for operation in (
                    GsBind.get_uid_by_game(ACTOR, BOT),
                    GsBind.select_data_list(ACTOR, BOT),
                    GsBind.delete_uid(ACTOR, BOT, "000000002"),
                    get_all_bind_uid(BOT, ACTOR),
                ):
                    try:
                        await operation
                    except NotImplementedError:
                        pass
                    else:
                        raise AssertionError("owner data escaped its invocation scope")
    result["binding_list_rows"], result["list_without_adapter"] = await binding_list_probe(
        mode, phase, GsBind
    )
    (
        result["binding_fields"],
        result["binding_cardinality"],
        result["conditional_update"],
    ) = await binding_fields_probe(mode, phase, GsBind)
    result["uid_insert_group"] = await uid_insert_group_probe(mode, phase, GsBind)
    result["binding_edges"] = await binding_edges_probe(mode, phase, GsBind)
    result["filtered_update"] = await filtered_update_probe(mode, phase, GsBind)
    if role_updates:
        result["role_update"] = await role_update_probe(mode, phase, GsBind)
    if role_upserts:
        result["role_upsert"] = await role_upsert_probe(mode, phase, GsBind)
    result["batch"] = await batch_probe(mode, phase, GsBind, expect_batch_unavailable)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--current", action="store_true", help="use the current verified native core and SDK")
    parser.add_argument("--only-filtered-updates", action="store_true", help="compare scoped updates and reopen")
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--role-upserts", action="store_true", help="compare role-based binding inserts and updates")
    parser.add_argument("--only-role-upserts", action="store_true", help="run just the role upsert cases, including reopen")
    parser.add_argument("--only-distinct", action="store_true", help="compare distinct binding columns and SQLAlchemy rows")
    parser.add_argument("--role-updates", action="store_true", help="compare updates addressed by game and role, including collisions across owners")
    parser.add_argument("--expect-batch-unavailable", action="store_true",
                        help="verify the historical worker rejects owner-scoped batch inserts")
    parser.add_argument("--mode", choices=["native", "loader"], help=argparse.SUPPRESS)
    parser.add_argument("--phase", choices=["write", "reopen"], help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.only_filtered_updates and (args.only_distinct or args.only_role_upserts or args.role_updates
                                       or args.role_upserts or args.expect_batch_unavailable):
        parser.error("--only-filtered-updates cannot be combined with other binding checks")
    if args.only_distinct and (args.only_role_upserts or args.role_updates or args.role_upserts or args.expect_batch_unavailable):
        parser.error("--only-distinct cannot be combined with other binding checks")
    if args.only_role_upserts:
        if args.role_updates or args.expect_batch_unavailable:
            parser.error("--only-role-upserts cannot be combined with other binding checks")
        args.role_upserts = True
    if args.expect_batch_unavailable and not args.worker:
        parser.error("historical comparison requires an explicit --worker")
    if args.mode:
        result = asyncio.run(probe(args.mode, args.phase, args.worker, args.expect_batch_unavailable, args.role_updates, args.role_upserts, args.only_role_upserts, args.only_distinct, args.only_filtered_updates))
    else:
        if args.current:
            from contracts.support.reference import COMMIT as REFERENCE_COMMIT, REFERENCE, copy_reference
        else:
            from contracts.support.native_contract import REFERENCE_COMMIT, copy_reference

            REFERENCE = ROOT / ".sayu-local/reference"

        result = {"reference": REFERENCE_COMMIT}
        with tempfile.TemporaryDirectory(prefix="sayu-bindings-") as folder:
            from build_local import worker_archive

            worker = args.worker
            if worker is None:
                worker = Path(folder) / "worker.pyz"
                lock = json.loads((ROOT / "profiles/lock.json").read_bytes())
                worker.write_bytes(worker_archive(lock["starrail"], offline=True))
            result["worker_sha256"] = hashlib.sha256(worker.read_bytes()).hexdigest()
            for mode in ["native", "loader"]:
                work = Path(folder) / mode
                work.mkdir()
                if mode == "native":
                    copy_reference((args.reference or REFERENCE).resolve(), work)
                phases = []
                for phase in ["write", "reopen"]:
                    log = work / (phase + ".json")
                    command = [
                        str(args.loader_python.resolve()) if mode == "loader" else sys.executable,
                        "-I",
                        "-B",
                        "-X",
                        "utf8",
                        str(Path(__file__).resolve()),
                        "--mode",
                        mode,
                        "--worker",
                        str(worker.resolve()),
                        "--phase",
                        phase,
                        "--output",
                        str(log),
                        *(["--expect-batch-unavailable"] if args.expect_batch_unavailable else []),
                        *(["--role-updates"] if args.role_updates else []),
                        *(["--role-upserts"] if args.role_upserts else []),
                        *(["--only-role-upserts"] if args.only_role_upserts else []),
                        *(["--only-distinct"] if args.only_distinct else []),
                        *(["--only-filtered-updates"] if args.only_filtered_updates else []),
                    ]
                    env = {
                        k: v
                        for k, v in os.environ.items()
                        if k.upper() in {"SYSTEMROOT", "WINDIR", "LANG"}
                    }
                    env.update(TMP=str(work), TEMP=str(work), TMPDIR=str(work))
                    subprocess.run(command, cwd=work, env=env, check=True, timeout=45)
                    phases.append(json.loads(log.read_bytes()))
                result[mode] = phases
        # Native queries every adapter when bot_id is absent. Keep the measured
        # results for both engines while comparing explicit-adapter rows directly.
        if not args.only_role_upserts and not args.only_distinct and not args.only_filtered_updates:
            result["list_without_adapter"] = {
                mode: [phase.pop("list_without_adapter") for phase in result[mode]]
                for mode in ("native", "loader")
            }
        if args.expect_batch_unavailable:
            result["historical_batch"] = {
                mode: [phase.pop("batch") for phase in result[mode]] for mode in ("native", "loader")
            }
        for enabled, label in ((args.role_updates, "role_update"), (args.role_upserts, "role_upsert")):
            if enabled:
                result[label + "_other_owners"] = {
                    mode: [phase[label][1:] for phase in result[mode]] for mode in ("native", "loader")
                }
                for mode in ("native", "loader"):
                    for phase in result[mode]:
                        phase[label] = phase[label][0]
        if result["native"] != result["loader"]:
            raise AssertionError(result)
        result["owner_denials_verified"] = True
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
