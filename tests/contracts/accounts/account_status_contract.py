"""Run the original account counters and inventory cards against the same inert, isolated inventory."""

import asyncio
import hashlib
import sys
import time

from contracts.mys.fixture_role_ids import OTHER_OWNER_ROLE, OTHER_ROLE, PRIMARY_ROLE
from contracts.mys.mys_package_session_fixture import ACCOUNT, COOKIE, handler_trace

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


def check_lifecycle(native, loader, reference, spec, *, finished=True):
    for data, final in ((native, "shutdown"), (loader, "PluginRuntime.stop")):
        assert data["reference"] == reference and data["commit"] == spec["commit"]
        assert data["snapshot"] == spec["snapshot_sha256"]
        life = data["lifecycle"]
        assert life["scheduler_stopped"]
        if finished:
            assert life["finished"][-1] == final and life["scheduler_started"]
        yield data


def compare(native, loader, reference, spec):
    for data in check_lifecycle(native, loader, reference, spec):
        assert len(data["counter_cases"]) == 2
    assert native["counter_cases"] == loader["counter_cases"]
    assert loader["lifecycle"]["registry_retired"]
    return dict(reference=reference, snapshot=spec["snapshot_sha256"], worker_sha256=loader["worker_sha256"],
                counters=native["counter_cases"], status="matched",
                native_imports=native["lifecycle"].get("import_errors", []),
                loader_imports=loader["lifecycle"]["failed_modules"])


def footers():
    from PIL import Image
    from gsuid_core.utils.image.image_tools import add_footer, get_v4_footer

    results = []
    for width, custom in ((0, None), (97, None), (126, Image.new("RGBA", (63, 11), (10, 20, 30, 90)))):
        image = Image.new("RGBA", (185, 90), "white")
        assert add_footer(image, width, custom) is image
        results.append(hashlib.sha256(image.tobytes()).hexdigest())
    with get_v4_footer() as footer:
        results.append(hashlib.sha256(footer.tobytes()).hexdigest())
    assert len(set(results)) == 4
    return results


def load_models():
    # Declare the fixture's model dependencies before native startup migration.
    from gsuid_core.utils.database.models import GsBind, GsUser, GsPush

    return GsBind, GsUser, GsPush


async def exercise_cards(send, scenarios, hits, *, loader):
    from gsuid_core.sv import SV
    from gsuid_core.utils.database.base_models import Bind, User, Push
    GsBind, GsUser, GsPush = load_models()

    role = OTHER_OWNER_ROLE
    models = {}
    for base, model in ((Bind, GsBind), (User, GsUser), (Push, GsPush)):
        assert model in base.__subclasses__()
        models[model.__name__] = [(k, v.title) for k, v in model.model_fields.items()]

    service = SV("Synthetic binding card fixture", area="DIRECT")

    @service.on_fullmatch("fixturecardbind", prefix=False, block=True)
    async def bind(bot, ev):
        from gsuid_core.utils._mihoyo_compat import ensure_legacy_mihoyo_tables

        await ensure_legacy_mihoyo_tables()
        await ensure_legacy_mihoyo_tables()
        await GsBind.insert_uid(ev.user_id, ev.bot_id, role)
        assert await GsBind.get_uid_list_by_game(ev.user_id, ev.bot_id) == [role]
        await GsBind.insert_uid(ev.user_id, ev.bot_id, role, game_name="pp")
        assert await GsBind.get_uid_list_by_game(ev.user_id, ev.bot_id, "pp") == [role]
        assert await GsBind.delete_uid(ev.user_id, ev.bot_id, role, "pp") == 0
        assert not await GsBind.get_uid_list_by_game(ev.user_id, ev.bot_id, "pp")
        await bot.send("bound")

    @service.on_fullmatch("fixturecardwrite", prefix=False, block=True)
    async def store(bot, ev):
        await GsUser.insert_data(
            user_id=ev.user_id, bot_id=ev.bot_id, uid=role, pp_uid=role, mys_id=ACCOUNT,
            cookie=COOKIE, stoken=COOKIE, sign_switch="on",
        )
        saved = await GsUser.select_data_by_uid(role, "pp")
        assert saved and saved.user_id == ev.user_id and saved.pp_uid == role
        await bot.send("stored")

    command = "core绑定信息"
    cards, delivery, denied, errors = {}, {}, {}, {}
    serial = 0

    async def request(text, actor="A", adapter="fixture", **flags):
        nonlocal serial
        serial += 1
        hits.clear()
        parts = await send(actor, text, serial, adapter, bot_self_id="fixture", **flags)
        assert not hits
        return parts

    async def card(label, actor="A", adapter="fixture"):
        calls = []
        # Native dispatch logs callback failures; Worker.handle propagates
        # them. Inspect the same unmodified coroutine boundary on both sides.
        def observe(frame, event, arg):
            if frame.f_code.co_name != "get_user_card":
                return None
            frame.f_trace_lines = False
            if event == "exception" and arg[0] is ValueError:
                if "GsPush" in str(arg[1]) and "sr_uid" in str(arg[1]):
                    errors[label] = "ValueError: missing GsPush.sr_uid"
            return observe

        previous = sys.gettrace()
        with handler_trace(calls, ("send_bind_card", "get_user_card")):
            sys.settrace(observe)
            try:
                parts = await request(command, actor, adapter)
            except ValueError as exc:
                if not loader or label not in errors or type(exc) is not ValueError:
                    raise
                parts = []
            finally:
                sys.settrace(previous)
        assert any(name.endswith(".core_user.send_bind_card") for name in calls), label
        assert any(name.endswith(".draw_user_card.get_user_card") for name in calls), label
        if label in errors:
            assert not parts
            return
        raw = send.plugin_output if loader else parts
        assert len(raw) == 1 and raw[0]["image_bytes"] > 0, label
        assert len(parts) == 1 and parts[0]["image_bytes"] > 0, label
        cards[label] = raw[0]
        delivery[label] = parts[0]

    # Re-read the same role under a second owner before and after storing.
    for label, actor, adapter, prepare in (
        ("empty", "A", "fixture", None),
        ("other", "B", "fixture", None),
        ("adapter", "A", "elsewhere", None),
        ("bound", "A", "fixture", "bind"),
        ("shared-before", "D", "fixture", "bind"),
        ("stored", "A", "fixture", "write"),
        ("shared-after", "D", "fixture", None),
        ("other-after", "B", "fixture", None),
        ("adapter-after", "A", "elsewhere", None),
    ):
        if prepare:
            expected = "bound" if prepare == "bind" else "stored"
            assert await request("fixturecard" + prepare, actor) == [{"text": expected}]
        await card(label, actor, adapter)
    if loader:
        from port_errors import Unsupported

        for flag, value in (("account", False), ("owner", False), ("private", False), ("group", True)):
            calls = []
            with handler_trace(calls, ("send_bind_card",)):
                try:
                    await request(command, **{flag: value})
                except Unsupported:
                    assert not calls and not hits
                    denied[flag] = True
                else:
                    raise AssertionError(flag)

    inputs = {name: text for name, _, text in scenarios}
    await card("game-empty", "C")
    for name in ("bind", "second", "switch", "remove", "remove_last"):
        assert await request(inputs[name], "C")
        await card(name, "C")
    return dict(errors=errors, cards=cards, delivery=delivery, denied=denied, models=models, footers=footers())


def compare_cards(native, loader, reference, spec):
    for data in check_lifecycle(native, loader, reference, spec):
        for images in (data["cards"], data["delivery"]):
            assert images["other"] == images["other-after"]
            assert images["adapter"] == images["adapter-after"]
            assert len({images[k]["sha256"] for k in ("empty", "bound", "stored")}) == 3
            assert images["game-empty"] == images["remove_last"]
            if spec["package"] == "StarRailUID":
                assert set(data["errors"]) == {"bind", "second", "switch", "remove"}
            else:
                assert not data["errors"]
                assert len({images[k]["sha256"] for k in ("game-empty", "bind", "second")}) == 3
        assert data["cards"].keys() == data["delivery"].keys()
        for name, image in data["cards"].items():
            for field in ("size", "pixels"):
                assert image[field] == data["delivery"][name][field], (name, field)
    assert native["cards"]["shared-before"] != native["cards"]["shared-after"]
    assert loader["cards"]["shared-before"] == loader["cards"]["shared-after"]
    assert loader["cards"].keys() == native["cards"].keys()
    matched = {name: image for name, image in native["cards"].items() if name != "shared-after"}
    for name, image in matched.items():
        assert loader["cards"][name] == image, name
    for key in ("models", "footers", "errors"):
        assert native[key] == loader[key], key
    assert all(loader["denied"][name] for name in ("account", "owner", "private", "group"))
    assert loader["lifecycle"]["textures_retired"]
    return dict(reference=reference, snapshot=spec["snapshot_sha256"], worker_sha256=loader["worker_sha256"],
                errors=native["errors"], cards=matched, delivery=loader["delivery"], denied=loader["denied"],
                owner_difference="shared-after", status="matched-except-owner-isolation")
