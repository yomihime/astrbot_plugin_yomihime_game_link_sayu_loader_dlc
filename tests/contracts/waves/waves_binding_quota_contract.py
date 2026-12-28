"""Compare the original Waves credential-UID lookup and binding quota across a restart.

Use the upstream_account_contract CLI with --profile waves --mode native or loader
(pass --worker and --worker-sha256 on the loader run), then compare NATIVE LOADER.
All accounts and roles are synthetic. No publisher or live chat connection is used.
"""

import argparse
import json
import os
from pathlib import Path
import runpy
import sys

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.accounts import upstream_account_contract as contract
from contracts.mys.fixture_role_ids import (
    OTHER_OWNER_ROLE,
    OTHER_ROLE,
    PRIMARY_ROLE,
    RAIL_ROLE,
    SECOND_BINDING_ROLE,
)
from contracts.waves.waves_owner_preference_contract import OWNERS, generations, offline_startup

PHASE = "SAYU_WAVES_BIND_QUOTA_PHASE"
VALID = contract.SYNTHETIC
ROWS = (
    # The upstream query tests cookie/status, preserves duplicates and does not filter game or is_login.
    (
        (PRIMARY_ROLE, VALID, None, 3),
        (PRIMARY_ROLE, VALID, "", 2),
        (OTHER_ROLE, "", None, 3),
        (RAIL_ROLE, VALID, "expired", 3),
    ),
    ((OTHER_OWNER_ROLE, VALID, None, 3),),
    ((RAIL_ROLE, VALID, None, 3),),
)


async def child(key, mode, work, libraries, stack, lifecycle, *_):
    assert key == "waves"
    if mode == "loader":
        lifecycle["resource_broker"] = contract.install_loader_io(stack, work)
    else:
        runpy.run_path(str(contract.ROOT / "worker/worker_storage.py"))[
            "install_write_guard"
        ](work, work / "data")
    sys.addaudithook(contract.offline)
    offline_startup(stack)
    backend = (
        contract.loader(work, key, lifecycle)
        if mode == "loader"
        else contract.native(work, contract.LOCK[key]["package"], libraries, lifecycle)
    )
    phase = int(os.environ[PHASE])
    observations = {}
    async with backend as (send, _):
        from gsuid_core.sv import SV
        from gsuid_core.utils.database.base_models import with_session

        models = next(
            mod
            for name, mod in sys.modules.copy().items()
            if name.endswith(".utils.database.models") and hasattr(mod, "WavesUser")
        )
        service = SV("Fixture binding eligibility", area="DIRECT")

        @with_session
        async def seed(cls, session, actor, adapter):
            for uid, cookie, status, game in ROWS[OWNERS.index((actor, adapter))]:
                session.add(
                    cls(
                        user_id=actor,
                        bot_id=adapter,
                        uid=uid,
                        cookie=cookie,
                        status=status,
                        game_id=game,
                        is_login=False,
                    )
                )

        @service.on_fullmatch("eligibilityseed", prefix=False, block=True)
        async def seed_rows(bot, ev):
            assert phase == 1
            await seed(models.WavesUser, ev.user_id, ev.bot_id)
            await bot.send("seeded")

        @service.on_fullmatch("eligibilityread", prefix=False, block=True)
        async def read(bot, ev):
            eligible = await models.WavesUser.select_user_cookie_uids(ev.user_id)
            bound = await models.WavesBind.get_uid_list_by_game(ev.user_id, ev.bot_id)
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
            for i, uid in enumerate(
                (
                    PRIMARY_ROLE,
                    OTHER_ROLE,
                    RAIL_ROLE,
                    SECOND_BINDING_ROLE,
                    OTHER_OWNER_ROLE,
                )
            ):
                observations[f"bind_{i}"] = await call(OWNERS[0], "ww绑定" + uid)
        await snapshot("end")
    return {
        "phase": phase,
        "pid": os.getpid(),
        "cases": observations,
        "lifecycle": lifecycle,
    }


def compare(native, loader):
    assert (
        native["snapshot"] == loader["snapshot"]
        and native["commit"] == loader["commit"]
    )
    assert loader["worker_origin"] == "frozen"
    for material, shared in ((native, True), (loader, False)):
        first, second = material["phases"]
        assert (
            first["phase"] == 1
            and second["phase"] == 2
            and first["pid"] != second["pid"]
        )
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
        assert (
            first["lifecycle"]["scheduler_stopped"]
            and second["lifecycle"]["scheduler_stopped"]
        )
    for i in (0, 1, 2, 4):
        assert (
            native["phases"][0]["cases"][f"bind_{i}"]
            == loader["phases"][0]["cases"][f"bind_{i}"]
        )
    print(
        "4/5 binding replies identical; 1 documented adapter-isolation difference; same-owner rows survive restart"
    )


if __name__ == "__main__":
    if sys.argv[1:2] == ["compare"]:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("native", type=Path)
        parser.add_argument("loader", type=Path)
        args = parser.parse_args(sys.argv[2:])
        compare(
            json.loads(args.native.read_bytes()), json.loads(args.loader.read_bytes())
        )
    elif "--child" in sys.argv and PHASE not in os.environ:
        generations(script=__file__, phase_env=PHASE, count=2)
    else:
        contract.__file__ = __file__
        contract.child = child
        contract.main()
