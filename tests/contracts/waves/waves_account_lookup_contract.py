"""Compare local WavesUser lookups with the frozen worker in two fresh processes.

Use the accounts upstream_account CLI for --profile waves --mode native/loader.
For the worker pass --worker and --worker-sha256. Run compare NATIVE.json LOADER.json.
All publisher access is disabled. Only synthetic owners and role rows are seeded.
"""

import importlib
import json
import os

from contracts.accounts import upstream_account_contract as contract
from contracts.mys.fixture_role_ids import OTHER_OWNER_ROLE, OTHER_ROLE, PRIMARY_ROLE, RAIL_ROLE, SECOND_BINDING_ROLE
from contracts.waves.waves_owner_rows_contract import (
    OWNERS,
    databases,
    models,
    offline_backend,
    owner_case,
    paired_phases,
    reject_http,
)

PHASE = "WAVES_LOOKUP_FIXTURE_PHASE"
COOKIE = contract.SYNTHETIC
# A duplicate exact row, a second game, an explicit game-zero row, and an empty credential.
ROWS = (
    (PRIMARY_ROLE, 0, "legacy", COOKIE),
    (PRIMARY_ROLE, 3, "waves-first", COOKIE),
    (PRIMARY_ROLE, 3, "waves-last", ""),
    (PRIMARY_ROLE, 2, "pgr", COOKIE),
    (OTHER_ROLE, 3, "empty", ""),
)
# The exact query and the attribute search have different game-zero rules.
# The original SQLite lookup has no ORDER BY: these projections check this fixture's builds.
LOOKUPS = (
    ("exact", PRIMARY_ROLE, None, "legacy"),
    ("exact", PRIMARY_ROLE, 3, "waves-first"),
    ("exact", PRIMARY_ROLE, 2, "pgr"),
    ("exact", PRIMARY_ROLE, 0, "legacy"),
    ("exact", PRIMARY_ROLE, 9, None),
    ("exact", OTHER_ROLE, 3, "empty"),
    ("exact", "", 3, None),
    ("uid", PRIMARY_ROLE, 3, "legacy"),
    ("uid", PRIMARY_ROLE, 2, "legacy"),
    ("uid", PRIMARY_ROLE, 9, "legacy"),
    ("uid", OTHER_ROLE, 2, None),
    ("cookie", "present", 3, "legacy"),
    ("cookie", "empty", 3, "waves-last"),
    ("created_time", None, 3, "legacy"),
    ("absent_attribute", "fixture", 3, "AttributeError"),
    ("bound", PRIMARY_ROLE, 3, True),
    ("bound", OTHER_ROLE, 3, False),
)


def stored_rows(work):
    """Read only fixture ownership and game discriminators, omitting all credentials."""
    owners = {}
    for _, db in databases(work, "wavesuser"):
        for actor, adapter, label, game in db.execute(
            "SELECT user_id, bot_id, platform, game_id FROM wavesuser ORDER BY id"
        ):
            owners.setdefault(f"{actor}/{adapter}", []).append([label, game])
    return owners


async def child(key, mode, work, libraries, stack, lifecycle, *_):
    backend = offline_backend(key, mode, work, libraries, stack, lifecycle)
    phase = int(os.environ[PHASE])
    cases, attempts = [], []
    before_start = stored_rows(work)
    async with backend as (send, _handlers):
        after_start = stored_rows(work)
        from gsuid_core.sv import SV
        from gsuid_core.utils.database.base_models import with_session

        module = models()
        model, model_module = module.WavesUser, module.__name__
        weights = importlib.import_module(model_module.rsplit(".database.", 1)[0] + ".custom_weight")

        reject_http(stack, attempts)

        service = SV("Synthetic owner lookup fixture", area="DIRECT")

        @with_session
        async def seed(cls, session, user_id, bot_id):
            session.add_all([
                cls(user_id=user_id, bot_id=bot_id, uid=uid, game_id=game, platform=marker,
                    cookie=stub, is_login=False)
                for uid, game, marker, stub in ROWS
            ])

        @service.on_prefix("lookupfixture", prefix=False, block=True)
        async def observe(bot, ev):
            text = ev.text.strip()
            owner = ev.user_id, ev.bot_id
            if text == "seed":
                assert phase == 1 and owner in OWNERS
                await seed(model, *owner)
                await bot.send("seeded")
                return
            field, value, game, _ = LOOKUPS[int(text)]
            try:
                if field == "bound":
                    result = await weights._login_bound(value, *owner)
                else:
                    if field == "exact":
                        row = await model.select_waves_user(value, *owner, game_id=game)
                    else:
                        if field == "cookie":
                            value = COOKIE if value == "present" else ""
                        row = await model.get_user_by_attr(*owner, field, value, game_id=game)
                    result = [row.user_id, row.bot_id, row.platform] if row is not None else None
            except Exception as exc:
                result = {"error": type(exc).__name__}
            await bot.send(json.dumps(result))

        async def observe_all(owner, seeded):
            for index, (field, value, game, _) in enumerate(LOOKUPS):
                parts = await send(owner[0], f"lookupfixture {index}", len(cases), owner[1])
                assert len(parts) == 1 and set(parts[0]) == {"text"}
                cases.append({"owner": list(owner), "seeded": seeded, "field": field,
                              "value": value, "game_id": game, "result": json.loads(parts[0]["text"])})

        for owner in OWNERS:
            if phase == 1:
                await observe_all(owner, False)
                assert await send(owner[0], "lookupfixture seed", len(cases), owner[1]) == [{"text": "seeded"}]
            await observe_all(owner, True)
        denied = None
        if mode == "loader":
            denied = json.loads((await send("A", "lookupfixture 1", len(cases), "onebot", account=False))[0]["text"])
    return dict(pid=os.getpid(), phase=phase, cases=cases, denied=denied,
                before_start=before_start, after_start=after_start, after_stop=stored_rows(work),
                http_attempts=attempts, lifecycle=lifecycle)


def expected_result(case, marker):
    if not case["seeded"]:
        return False if case["field"] == "bound" else None
    if case["field"] == "absent_attribute":
        return {"error": "AttributeError"}
    if marker is None or case["field"] == "bound":
        return marker
    return [*case["owner"], marker]


def compare(native, loader):
    known_migration = {("exact", 3): "legacy", ("exact", 0): None, ("uid", 2): "pgr", ("uid", 9): None}
    for phases in paired_phases(native, loader, 2):
        saved = {"/".join(owner): [[marker, game] for _, game, marker, _ in ROWS] for owner in OWNERS}
        assert phases[0]["before_start"] == phases[0]["after_start"] == {}
        assert phases[0]["after_stop"] == phases[1]["before_start"] == saved
        after = {owner: [[marker, 3 if game == 0 else game] for marker, game in rows]
                 for owner, rows in saved.items()}
        assert phases[1]["after_start"] == phases[1]["after_stop"] == after
        for phase in phases:
            assert not phase["http_attempts"]
            assert len(phase["cases"]) == len(OWNERS) * len(LOOKUPS) * (2 if phase["phase"] == 1 else 1)
            for i, case in enumerate(phase["cases"]):
                field, value, game, marker = LOOKUPS[i % len(LOOKUPS)]
                assert (case["field"], case["value"], case["game_id"]) == (field, value, game)
                if phase["phase"] == 2 and value == PRIMARY_ROLE:
                    marker = known_migration.get((field, game), marker)
                assert case["result"] == expected_result(case, marker), (phase["phase"], case)
    count = 0
    for left, right in zip(native["phases"], loader["phases"], strict=True):
        assert right["denied"] == {"error": "Unsupported"}
        for a, b in zip(left["cases"], right["cases"], strict=True):
            count += 1
            assert a == b, (left["phase"], a["field"], a["game_id"])
    print(f"{count} Waves user lookups matched")


def run_case(parser):
    owner_case(parser, child, compare, phase=PHASE, count=2)


QUOTA_PHASE = "SAYU_WAVES_BIND_QUOTA_PHASE"
QUOTA_ROWS = (
    # The upstream query tests cookie/status, preserves duplicates and does not filter game or is_login.
    (
        (PRIMARY_ROLE, COOKIE, None, 3),
        (PRIMARY_ROLE, COOKIE, "", 2),
        (OTHER_ROLE, "", None, 3),
        (RAIL_ROLE, COOKIE, "expired", 3),
    ),
    ((OTHER_OWNER_ROLE, COOKIE, None, 3),),
    ((RAIL_ROLE, COOKIE, None, 3),),
)


async def quota_child(key, mode, work, libraries, stack, lifecycle, *_):
    backend = offline_backend(key, mode, work, libraries, stack, lifecycle)
    phase = int(os.environ[QUOTA_PHASE])
    observations = {}
    async with backend as (send, _):
        from gsuid_core.sv import SV
        from gsuid_core.utils.database.base_models import with_session

        module = models()
        service = SV("Fixture binding eligibility", area="DIRECT")

        @with_session
        async def seed(cls, session, actor, adapter):
            for uid, cookie, status, game in QUOTA_ROWS[OWNERS.index((actor, adapter))]:
                session.add(cls(user_id=actor, bot_id=adapter, uid=uid, cookie=cookie,
                                status=status, game_id=game, is_login=False))

        @service.on_fullmatch("eligibilityseed", prefix=False, block=True)
        async def seed_rows(bot, ev):
            assert phase == 1
            await seed(module.WavesUser, ev.user_id, ev.bot_id)
            await bot.send("seeded")

        @service.on_fullmatch("eligibilityread", prefix=False, block=True)
        async def read(bot, ev):
            eligible = await module.WavesUser.select_user_cookie_uids(ev.user_id)
            bound = await module.WavesBind.get_uid_list_by_game(ev.user_id, ev.bot_id)
            await bot.send(json.dumps({"eligible": eligible, "bound": bound}))

        async def call(owner, text):
            parts = await send(owner[0], text, len(observations), owner[1])
            assert len(parts) == 1 and set(parts[0]) == {"text"}, parts
            return parts[0]["text"]

        async def snapshot(name):
            observations[name] = [
                json.loads(await call(owner, "eligibilityread")) for owner in OWNERS
            ]

        if phase == 1:
            await snapshot("empty")
            for owner in OWNERS:
                assert await call(owner, "eligibilityseed") == "seeded"
            await snapshot("seeded")
            roles = (PRIMARY_ROLE, OTHER_ROLE, RAIL_ROLE, SECOND_BINDING_ROLE, OTHER_OWNER_ROLE)
            for i, uid in enumerate(roles):
                observations[f"bind_{i}"] = await call(OWNERS[0], "ww绑定" + uid)
        await snapshot("end")
    return {
        "phase": phase,
        "pid": os.getpid(),
        "cases": observations,
        "lifecycle": lifecycle,
    }


def compare_quota(native, loader):
    for (first, second), shared in zip(paired_phases(native, loader, 2), (True, False), strict=True):
        obs = first["cases"]
        assert obs["empty"] == [{"eligible": [], "bound": None}] * 3
        a = [PRIMARY_ROLE, PRIMARY_ROLE]
        e = (
            [a + [RAIL_ROLE], [OTHER_OWNER_ROLE], a + [RAIL_ROLE]]
            if shared
            else [a, [OTHER_OWNER_ROLE], [RAIL_ROLE]]
        )
        assert obs["seeded"] == [{"eligible": x, "bound": None} for x in e], obs[
            "seeded"
        ]
        roles = [PRIMARY_ROLE, OTHER_ROLE, RAIL_ROLE] + (
            [SECOND_BINDING_ROLE] if shared else []
        )
        for i, role in enumerate(roles):
            assert f"特征码[{role}]绑定成功" in obs[f"bind_{i}"], obs[f"bind_{i}"]
        for i in range(len(roles), 5):
            assert obs[f"bind_{i}"] == "[鸣潮] 绑定特征码达到上限", obs[f"bind_{i}"]
        assert obs["end"] == [
            {"eligible": x, "bound": roles[::-1] if i == 0 else None}
            for i, x in enumerate(e)
        ]
        assert second["cases"]["end"] == obs["end"]
    for i in (0, 1, 2, 4):
        assert (
            native["phases"][0]["cases"][f"bind_{i}"]
            == loader["phases"][0]["cases"][f"bind_{i}"]
        )
    print(
        "4/5 binding replies identical; 1 documented adapter-isolation difference; same-owner rows survive restart"
    )


def run_binding_quota(parser):
    owner_case(parser, quota_child, compare_quota, phase=QUOTA_PHASE, count=2)
