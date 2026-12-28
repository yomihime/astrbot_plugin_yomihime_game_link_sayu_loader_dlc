"""Run the pinned Waves personal UID-display callbacks across three fresh processes.

Use the upstream_account_contract native/loader CLI, then compare the two JSON
receipts with "compare NATIVE LOADER". No login credentials or live services.
"""

import importlib
import json
import os
import sys

from contracts.waves.waves_owner_rows_contract import (
    OWNERS,
    databases,
    models,
    offline_backend,
    owner_case,
    paired_phases,
    reject_http,
)

UID = "100000098"
MASK = "10****98"


def committed(work):
    result = {}
    for _, db in databases(work, "wavesuser"):
        for user, bot, pref, login, cookie in db.execute(
            "SELECT user_id,bot_id,hide_uid_self_value,is_login,cookie FROM wavesuser "
            "WHERE uid=? AND game_id=3",
            (UID,),
        ):
            assert (user, bot) in OWNERS and not login and not cookie
            key = user + "/" + bot
            assert key not in result
            result[key] = pref
    return result


async def child(key, mode, work, libraries, stack, lifecycle, *_):
    phase = int(os.environ["WAVES_PREF_FIXTURE_PHASE"])
    runtime = offline_backend(key, mode, work, libraries, stack, lifecycle)
    before = committed(work)
    cases, attempts = [], []
    async with runtime as (send, handlers):
        from gsuid_core.sv import SV
        from gsuid_core.utils.database.base_models import with_session

        assert all(
            any(h.endswith(name) for h in handlers)
            for name in (".send_config_ev", ".send_waves_bind_uid_msg")
        )
        model = models().WavesUser
        setup = SV("Synthetic empty Waves profile row", area="DIRECT")

        @with_session
        async def insert(cls, session, actor, adapter):
            session.add(cls(user_id=actor, bot_id=adapter, uid=UID, game_id=3, cookie="", is_login=False))

        @setup.on_fullmatch("seedlocalpref", prefix=False, block=True)
        async def seed(bot, ev):
            assert phase == 1 and (ev.user_id, ev.bot_id) in OWNERS
            await insert(model, ev.user_id, ev.bot_id)
            await bot.send("seeded")

        reject_http(stack, attempts)

        async def call(owner, text):
            actor, adapter = owner
            parts = await send(actor, text, phase * 100 + len(cases), adapter)
            cases.append(
                dict(
                    actor=actor,
                    adapter=adapter,
                    input=text,
                    parts=parts,
                    state=committed(work),
                )
            )
            return parts

        if phase == 1:
            for owner in OWNERS:
                await call(owner, "ww绑定" + UID)
            await call(
                OWNERS[0], "ww设置隐藏UID"
            )  # Binding alone has no private preference row.
            for owner in OWNERS:
                assert await call(owner, "seedlocalpref") == [{"text": "seeded"}]
            await call(OWNERS[0], "ww设置隐藏UID")
        for owner in OWNERS:
            await call(owner, "ww查看")
        if phase == 2:
            await call(OWNERS[0], "ww设置取消隐藏UID")
            for owner in OWNERS:
                await call(owner, "ww查看")
    return dict(
        status="observed",
        pid=os.getpid(),
        before=before,
        after=committed(work),
        phase=phase,
        cases=cases,
        lifecycle=lifecycle,
        http_attempts=attempts,
    )


def compare(native, loader, *, known_projection=False):
    for phases in paired_phases(native, loader, 3):
        states = {"A/onebot": "on", "B/onebot": "", "A/other": ""}
        assert (
            phases[0]["before"] == {}
            and phases[0]["after"] == phases[1]["before"] == states
        )
        states["A/onebot"] = "off"
        assert phases[1]["after"] == phases[2]["before"] == phases[2]["after"] == states
        for phase in phases:
            assert phase["http_attempts"] == []
            for case in phase["cases"]:
                body = case["parts"][0]["text"]
                if case["input"] == "ww查看":
                    pref = case["state"][case["actor"] + "/" + case["adapter"]]
                    assert body.splitlines()[-1] == (MASK if pref == "on" else UID), (
                        body
                    )
                elif case["input"] == "ww设置隐藏UID":
                    if not case["state"]:
                        assert "102" in body or "登录" in body or "token" in body, body
                    else:
                        assert body == f"已开启隐藏UID!\n特征码[{MASK}]"
                elif case["input"] == "ww设置取消隐藏UID":
                    assert body == f"已关闭隐藏UID!\n特征码[{UID}]"
    for first, second in zip(native["phases"], loader["phases"], strict=True):
        for original, actual in zip(first["cases"], second["cases"], strict=True):
            # Check every part. Appending an action label can expose a hidden UID.
            assert original["parts"] == actual["parts"], "mismatched UID display or switch action"
            assert original == actual, "mismatched preference state"
    print("Three fresh processes per side matched for committed settings and all response parts.")


def run_case(parser):
    owner_case(parser, child, compare, phase="WAVES_PREF_FIXTURE_PHASE", count=3)


ROLE_UID = "200000097"


A, B, OTHER = OWNERS
ROLE_STEPS = (
    (A, "read", None),
    (A, "put EU", True),
    (A, "set clock", None),
    (A, "read", ["EU", 1987654321]),
    (A, "display", "EU"),
    (B, "read", None),
    (OTHER, "read", None),
    (B, "put SEA", True),
    (OTHER, "put HMT", True),
    (A, "put ASIA", False),
    (A, "display", "ASIA"),
    (A, "read", ["ASIA", 1987654321]),
    (B, "read", ["SEA", None]),
    (OTHER, "read", ["HMT", None]),
    (A, "clear clock", None),
    (A, "read", ["ASIA", None]),
    (A, "delete", 1),
    (A, "delete", 0),
    (A, "read", None),
    (B, "read", ["SEA", None]),
    (OTHER, "read", ["HMT", None]),
)


async def record_child(key, mode, work, libraries, stack, lifecycle, *_):
    backend = offline_backend(key, mode, work, libraries, stack, lifecycle)
    cases, attempts = [], []
    async with backend as (send, handlers):
        from gsuid_core.sv import SV

        name = next(
            key
            for key in sys.modules
            if key.endswith(".wutheringwaves_user.login_succ")
        )
        module = importlib.import_module(name)
        model = module.WavesUserSdk
        service = SV("Synthetic local role metadata", area="DIRECT")

        reject_http(stack, attempts)

        @service.on_prefix("rolefixture", prefix=False, block=True)
        async def command(bot, ev):
            action = ev.text.strip()
            user, adapter = ev.user_id, ev.bot_id
            try:
                if action.startswith("put "):
                    value = await model.upsert(user, adapter, ROLE_UID, action.split()[1])
                elif action == "set clock":
                    value = await model.update_bat_expires_at(
                        user, adapter, ROLE_UID, 1987654321
                    )
                elif action == "clear clock":
                    value = await model.update_bat_expires_at(user, adapter, ROLE_UID, None)
                elif action == "read":
                    row = await model.select_record(user, adapter, ROLE_UID)
                    value = [row.region, row.bat_expires_at] if row else None
                elif action == "delete":
                    value = await model.delete_record(user, adapter, ROLE_UID)
                elif action == "display":
                    record = module.WavesUser(user_id=user, bot_id=adapter, uid=ROLE_UID)
                    await module.login_success_msg(bot, ev, record, role_name="Fixture")
                    return
                else:
                    raise AssertionError(action)
            except Exception as exc:
                await bot.send("error:" + type(exc).__name__)
            else:
                await bot.send(json.dumps(value))

        for i, ((actor, adapter), action, _) in enumerate(ROLE_STEPS):
            parts = await send(actor, "rolefixture " + action, i, adapter)
            cases.append(dict(actor=actor, adapter=adapter, action=action, parts=parts))
        ordinary = None
        if mode == "loader":
            ordinary = await send(
                "B", "rolefixture read", 1001, "onebot", account=False
            )
    return dict(
        status="observed",
        cases=cases,
        ordinary=ordinary,
        http_attempts=attempts,
        lifecycle=lifecycle,
    )


def compare_record(native, loader):
    assert (
        native["snapshot"] == loader["snapshot"]
        and native["commit"] == loader["commit"]
    )
    for i, (case, (owner, action, value)) in enumerate(zip(native["cases"], ROLE_STEPS, strict=True)):
        assert (case["actor"], case["adapter"]) == owner and case["action"] == action
        text = case["parts"][0]["text"]
        if case["action"] == "display":
            assert f"（{value} 服）" in text and ROLE_UID in text
        else:
            assert json.loads(text) == value, i
    assert (
        native["cases"] == loader["cases"]
        and native["http_attempts"] == loader["http_attempts"] == []
    )
    assert loader["ordinary"] == [{"text": "error:Unsupported"}]
    print(
        "21 pinned role metadata calls matched including the two original success messages and three identities."
    )


def run_role_record(parser):
    owner_case(parser, record_child, compare_record)
