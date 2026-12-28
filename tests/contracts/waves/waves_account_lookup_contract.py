"""Compare local WavesUser lookups with the frozen worker in two fresh processes.

Use the upstream_account_contract.py CLI for --profile waves --mode native/loader.
For the worker pass --worker and --worker-sha256. Run compare NATIVE.json LOADER.json.
For the frozen 42 baseline add --expect-legacy-game-id-gap to compare.
All publisher access is disabled. Only synthetic owners and role rows are seeded.
"""

from contextlib import closing
import importlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import sys
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.accounts import upstream_account_contract as contract
from contracts.mys.fixture_role_ids import OTHER_ROLE, PRIMARY_ROLE
from contracts.waves.waves_owner_preference_contract import OWNERS, generations, offline_startup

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
    for path in (work / "data").rglob("*"):
        if path.suffix not in (".sqlite3", ".db"):
            continue
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='wavesuser' COLLATE NOCASE"
            ).fetchone():
                continue
            for actor, adapter, label, game in db.execute(
                "SELECT user_id, bot_id, platform, game_id FROM wavesuser ORDER BY id"
            ):
                owners.setdefault(f"{actor}/{adapter}", []).append([label, game])
    return owners


async def child(key, mode, work, libraries, stack, lifecycle, *_):
    if key != "waves":
        raise ValueError("this fixture uses the fixed Waves package")
    if mode == "loader":
        lifecycle["resource_broker"] = contract.install_loader_io(stack, work)
    else:
        runpy.run_path(str(contract.ROOT / "worker/worker_storage.py"))[
            "install_write_guard"
        ](work, work / "data")
    sys.addaudithook(contract.offline)
    offline_startup(stack)
    backend = (
        contract.loader(work, key, lifecycle) if mode == "loader"
        else contract.native(work, contract.LOCK[key]["package"], libraries, lifecycle)
    )
    phase = int(os.environ[PHASE])
    cases, attempts = [], []
    before_start = stored_rows(work)
    async with backend as (send, _handlers):
        after_start = stored_rows(work)
        import aiohttp
        import httpx
        import httpx2
        from gsuid_core.sv import SV
        from gsuid_core.utils.database.base_models import with_session

        model_module = next(
            name for name in sys.modules
            if name.endswith(".utils.database.models") and hasattr(sys.modules[name], "WavesUser")
        )
        model = sys.modules[model_module].WavesUser
        weights = importlib.import_module(model_module.rsplit(".database.", 1)[0] + ".custom_weight")

        def unexpected(*args, **kwargs):
            attempts.append("HTTP")
            raise AssertionError("unexpected HTTP during a local lookup")

        for client, method in (
            (aiohttp.ClientSession, "_request"), (httpx.Client, "send"),
            (httpx.AsyncClient, "send"), (httpx2.Client, "send"), (httpx2.AsyncClient, "send"),
        ):
            stack.enter_context(patch.object(client, method, unexpected))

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


def compare(native, loader, *, legacy_gap=False):
    assert native["snapshot"] == loader["snapshot"] and native["commit"] == loader["commit"]
    assert loader["worker_origin"] == "frozen"
    known_migration = {("exact", 3): "legacy", ("exact", 0): None, ("uid", 2): "pgr", ("uid", 9): None}
    for side, receipt in (("native", native), ("loader", loader)):
        phases = receipt["phases"]
        assert [p["phase"] for p in phases] == [1, 2] and phases[0]["pid"] != phases[1]["pid"]
        saved = {"/".join(owner): [[marker, game] for _, game, marker, _ in ROWS] for owner in OWNERS}
        assert phases[0]["before_start"] == phases[0]["after_start"] == {}
        assert phases[0]["after_stop"] == phases[1]["before_start"] == saved
        migrated = side == "native" or not legacy_gap
        after = {owner: [[marker, 3 if migrated and game == 0 else game] for marker, game in rows]
                 for owner, rows in saved.items()}
        assert phases[1]["after_start"] == phases[1]["after_stop"] == after
        for phase in phases:
            assert not phase["http_attempts"] and phase["lifecycle"]["scheduler_stopped"]
            assert len(phase["cases"]) == len(OWNERS) * len(LOOKUPS) * (2 if phase["phase"] == 1 else 1)
            for i, case in enumerate(phase["cases"]):
                field, value, game, marker = LOOKUPS[i % len(LOOKUPS)]
                assert (case["field"], case["value"], case["game_id"]) == (field, value, game)
                if phase["phase"] == 2 and migrated and value == PRIMARY_ROLE:
                    marker = known_migration.get((field, game), marker)
                assert case["result"] == expected_result(case, marker), (phase["phase"], case)
    count = differences = 0
    for left, right in zip(native["phases"], loader["phases"], strict=True):
        assert right["denied"] == {"error": "Unsupported"}
        for a, b in zip(left["cases"], right["cases"], strict=True):
            count += 1
            if a == b:
                continue
            assert legacy_gap and left["phase"] == 2 and a["value"] == PRIMARY_ROLE
            assert (a["field"], a["game_id"]) in known_migration
            assert {k: v for k, v in a.items() if k != "result"} == {k: v for k, v in b.items() if k != "result"}
            differences += 1
    assert differences == (len(OWNERS) * len(known_migration) if legacy_gap else 0)
    print(f"{count - differences}/{count} matched; {differences} legacy-game migration differences")


if __name__ == "__main__":
    if sys.argv[1:2] == ["compare"]:
        import argparse

        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("native", type=Path)
        parser.add_argument("loader", type=Path)
        parser.add_argument("--expect-legacy-game-id-gap", action="store_true")
        args = parser.parse_args(sys.argv[2:])
        compare(json.loads(args.native.read_bytes()), json.loads(args.loader.read_bytes()),
                legacy_gap=args.expect_legacy_game_id_gap)
    elif "--child" in sys.argv and PHASE not in os.environ:
        generations(script=__file__, phase_env=PHASE, count=2)
    else:
        contract.__file__ = __file__
        contract.child = child
        contract.main()
