"""Private native binding cards, observed through actual adapter and worker dispatch."""

from hashlib import sha256
import sys

from contracts.mys.fixture_role_ids import OTHER_OWNER_ROLE
from contracts.mys.mys_package_session_fixture import ACCOUNT, COOKIE, handler_trace


def footers():
    from PIL import Image
    from gsuid_core.utils.image.image_tools import add_footer, get_v4_footer

    results = []
    for width, custom in ((0, None), (97, None), (126, Image.new("RGBA", (63, 11), (10, 20, 30, 90)))):
        image = Image.new("RGBA", (185, 90), "white")
        assert add_footer(image, width, custom) is image
        results.append(sha256(image.tobytes()).hexdigest())
    with get_v4_footer() as footer:
        results.append(sha256(footer.tobytes()).hexdigest())
    assert len(set(results)) == 4
    return results


def load_models():
    # Declare the fixture's model dependencies before native startup migration.
    from gsuid_core.utils.database.models import GsBind, GsUser, GsPush

    return GsBind, GsUser, GsPush


async def exercise(send, scenarios, hits, *, loader):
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

    await card("empty")
    await card("other", "B")
    await card("adapter", adapter="elsewhere")
    assert await request("fixturecardbind") == [{"text": "bound"}]
    await card("bound")
    # Same role, different owner. Native looks up session fields by UID
    # alone. Deliberately preserve YGL owner isolation on the second read.
    assert await request("fixturecardbind", "D") == [{"text": "bound"}]
    await card("shared-before", "D")
    assert await request("fixturecardwrite") == [{"text": "stored"}]
    await card("stored")
    await card("shared-after", "D")
    await card("other-after", "B")
    await card("adapter-after", adapter="elsewhere")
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


def compare(native, loader, reference, spec):
    for data, final in ((native, "shutdown"), (loader, "PluginRuntime.stop")):
        assert data["reference"] == reference and data["commit"] == spec["commit"]
        assert data["snapshot"] == spec["snapshot_sha256"]
        life = data["lifecycle"]
        assert life["finished"][-1] == final and life["scheduler_started"] and life["scheduler_stopped"]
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
