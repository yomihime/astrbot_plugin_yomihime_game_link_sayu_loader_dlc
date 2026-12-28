"""Compare the fixed account model's clock update inside an awaited ORM leaf.

Run with upstream_account_contract's --profile waves --mode native|loader options.
The second process sees the same synthetic user and cookie on another adapter.
It is deliberately protected by Loader's separate owner database.
"""

import asyncio
import hashlib
import json
from pathlib import Path
import runpy
import sys
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.accounts import upstream_account_contract as contract
from contracts.mys.fixture_role_ids import OTHER_ROLE, PRIMARY_ROLE
from contracts.waves.waves_binding_cleanup_contract import databases
from contracts.waves.waves_owner_preference_contract import OWNERS, offline_startup


CLOCK = 1735689600


def snapshot(work):
    snap = {}
    for _path, db in databases(work):
        cursor = db.execute("SELECT * FROM WavesUser ORDER BY id")
        fields = [d[0] for d in cursor.description]
        for row in cursor:
            row = dict(zip(fields, row, strict=True))
            key = "/".join(row[k] for k in ("user_id", "bot_id", "platform"))
            created = row.pop("created_time")
            last = row.pop("last_used_time")
            snap[key] = [created, last, hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()]
    return snap


async def child(key, mode, work, libraries, stack, lifecycle, *_):
    assert key == "waves"
    if mode == "loader":
        lifecycle["resource_broker"] = contract.install_loader_io(stack, work)
    else:
        runpy.run_path(str(contract.ROOT / "worker/worker_storage.py"))["install_write_guard"](work, work / "data")
    sys.addaudithook(contract.offline)
    offline_startup(stack)
    handles = (contract.loader(work, key, lifecycle) if mode == "loader"
               else contract.native(work, contract.LOCK[key]["package"], libraries, lifecycle))
    async with handles as (send, _):
        from gsuid_core.sv import SV
        from gsuid_core.utils.database.base_models import with_session
        model = next(m.WavesUser for n, m in sys.modules.items()
                     if n.endswith(".utils.database.models") and hasattr(m, "WavesUser"))
        service = SV("Synthetic account usage clock", area="DIRECT")

        @with_session
        async def seed(cls, session, user_id, bot_id):
            for uid, game, label, cookie, created in (
                (PRIMARY_ROLE, 3, "primary", contract.SYNTHETIC, None),
                (OTHER_ROLE, 2, "same", contract.SYNTHETIC, 123),
                (PRIMARY_ROLE, 2, "other", "another-synthetic-token", None),
                (OTHER_ROLE, 3, "empty", "", None),
            ):
                session.add(cls(user_id=user_id, bot_id=bot_id, uid=uid, game_id=game,
                                platform=label, cookie=cookie, created_time=created))

        @service.on_prefix("clockfixture", prefix=False, block=True)
        async def observe(bot, ev):
            owner = (ev.user_id, ev.bot_id)
            if ev.text.strip() == "seed":
                await seed(model, *owner)
                await bot.send("seeded")
                return
            role, game = {"selected": (PRIMARY_ROLE, 3), "empty": (OTHER_ROLE, 3),
                          "missing": (OTHER_ROLE, 42)}[ev.text.strip()]
            with patch("time.time", return_value=CLOCK):
                try:
                    values = await asyncio.gather(model.update_last_used_time(role, *owner, game_id=game))
                    result = values[0]
                except Exception as exc:
                    result = type(exc).__name__
            await bot.send(json.dumps(result))

        for n, owner in enumerate(OWNERS):
            assert await send(owner[0], "clockfixture seed", n, owner[1]) == [{"text": "seeded"}]
        before = snapshot(work)
        assert len(before) == 4 * len(OWNERS)
        changes = {}
        for n, label in enumerate(("empty", "missing", "selected", "selected"), start=4):
            previous = snapshot(work)
            msg = (await send(OWNERS[0][0], "clockfixture " + label, n, OWNERS[0][1]))[0]
            after = snapshot(work)
            assert previous.keys() == after.keys()
            assert all(previous[k][2] == after[k][2] for k in before)
            changed = sorted(k for k in before if previous[k] != after[k])
            expected = []
            if n == 6:
                for pair in (OWNERS[:1] if mode == "loader" else (OWNERS[0], OWNERS[2])):
                    expected.extend("/".join((*pair, marker)) for marker in ("primary", "same"))
            assert changed == sorted(expected), (label, changed, expected)
            for k in changed:
                assert after[k][:2] == [123 if k.endswith("/same") else CLOCK, CLOCK]
            assert json.loads(msg["text"]) is (label == "selected"), (label, msg)
            changes[str(n)] = {"result": json.loads(msg["text"]), "changed": changed}
    assert snapshot(work) == after
    return {"changes": changes, "rows": len(after), "all_other_fields_preserved": True,
            "after_stop_matches": True, "lifecycle": lifecycle}


if __name__ == "__main__":
    contract.__file__ = __file__
    contract.child = child
    contract.main()
