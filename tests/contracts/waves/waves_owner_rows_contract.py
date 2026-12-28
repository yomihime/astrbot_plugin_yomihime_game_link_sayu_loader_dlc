"""Verify isolated Waves owner writes with the original touch or delete handler.

The touch case also checks a synthetic user with the same Cookie on another
adapter. Only the selected owner's last-used timestamp may change.
"""

import asyncio
from contextlib import closing
import hashlib
import json
import sqlite3
import sys
from unittest.mock import patch

from contracts.accounts import upstream_account_contract as contract
from contracts.mys.fixture_role_ids import OTHER_ROLE, PRIMARY_ROLE
from contracts.waves.owners import OWNERS, offline_backend, read_pair
from contracts.waves.waves_binding_cleanup_contract import databases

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


async def touch(key, mode, work, libraries, stack, lifecycle, *_):
    handles = offline_backend(key, mode, work, libraries, stack, lifecycle)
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


UID = "100000087"
LOGIN_UID = str(int(UID) + 1)
SEEDS = (("A", "onebot", 3), ("A", "onebot", 2), ("B", "onebot", 3), ("A", "other", 3))


def marker(actor, adapter, game):
    return f"nonlogin-fixture-{actor}-{adapter}-{game}"


def committed(data, uid=UID):
    rows = set()
    for path in data.rglob("*"):
        if path.suffix not in (".sqlite3", ".db"):
            continue
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE lower(name)='wavesuser'").fetchone():
                continue
            for actor, adapter, game, token, login in db.execute(
                "SELECT user_id,bot_id,game_id,cookie,is_login FROM wavesuser WHERE uid=?", (uid,)
            ):
                assert bool(login) == (uid == LOGIN_UID and (actor, adapter, game) == SEEDS[0])
                assert token == marker(actor, adapter, game)
                assert (actor, adapter, game) not in rows
                rows.add((actor, adapter, game))
    return sorted(rows)


async def delete(key, mode, work, libraries, stack, lifecycle, *_):
    backend = offline_backend(key, mode, work, libraries, stack, lifecycle)
    async with backend as (send, handlers):
        import aiohttp
        import httpx
        import httpx2
        from gsuid_core.sv import SV
        from gsuid_core.utils.database.base_models import with_session

        model = next(m.WavesUser for name, m in sys.modules.items()
                     if name.endswith(".utils.database.models") and hasattr(m, "WavesUser"))
        prepare = SV("Synthetic account row setup", area="DIRECT")

        @with_session
        async def insert(cls, session, actor, adapter, uid, game):
            session.add(cls(user_id=actor, bot_id=adapter, uid=uid, game_id=game,
                            cookie=marker(actor, adapter, game),
                            is_login=uid == LOGIN_UID and (actor, adapter, game) == SEEDS[0]))

        @prepare.on_prefix("seedaccount", prefix=False, block=True)
        async def seed(bot, ev):
            uid, game_text = ev.text.split()
            game = int(game_text)
            assert uid in (UID, LOGIN_UID)
            assert (ev.user_id, ev.bot_id, game) in SEEDS
            await insert(model, ev.user_id, ev.bot_id, uid, game)
            await bot.send("seeded")

        assert any(name.endswith(".send_waves_del_ck_msg") for name in handlers)
        attempts = []

        def unexpected(*args, **kwargs):
            attempts.append("HTTP")
            raise AssertionError("local delete attempted HTTP")

        for target, name in ((aiohttp.ClientSession, "_request"), (httpx.Client, "send"),
                             (httpx.AsyncClient, "send"), (httpx2.Client, "send"), (httpx2.AsyncClient, "send")):
            stack.enter_context(patch.object(target, name, unexpected))
        for offset, uid in enumerate((UID, LOGIN_UID)):
            for index, (actor, adapter, game) in enumerate(SEEDS, offset * len(SEEDS)):
                parts = await send(actor, f"seedaccount {uid} {game}", index, adapter)
                assert parts == [{"text": "seeded"}], (mode, parts)
        expected = set(SEEDS)
        assert committed(work / "data") == sorted(expected)
        cases = []
        for index, (actor, adapter, success) in enumerate((
            ("B", "other", False), ("A", "onebot", True), ("A", "onebot", False),
            ("B", "onebot", True), ("A", "other", True),
        ), 10):
            parts = await send(actor, "ww删除token " + UID, index, adapter)
            reply = "".join(p["text"] for p in parts)
            assert ("token删除成功!" if success else "不存在该特征码的token!") in reply, reply
            if success:
                expected.remove((actor, adapter, 3))
            assert committed(work / "data") == sorted(expected)
            cases.append(dict(actor=actor, adapter=adapter, removed=success, text=reply, rows=sorted(expected)))
        assert expected == {("A", "onebot", 2)}
        assert committed(work / "data", LOGIN_UID) == sorted(SEEDS)
        # The original login branch drops the actor and adapter predicates from
        # its DELETE. Each Loader private database still belongs to one owner.
        login_expected = set(SEEDS)
        login_delete = []
        for index, (actor, adapter, removes_row) in enumerate((
            ("B", "other", False), ("A", "onebot", True), ("A", "onebot", False)
        ), 20):
            parts = await send(actor, "ww删除token " + LOGIN_UID, index, adapter)
            reply = "".join(part["text"] for part in parts)
            if removes_row:
                assert "token删除成功!" in reply
                if mode == "native":
                    login_expected = {row for row in login_expected if row[2] != 3}
                else:
                    login_expected.remove(SEEDS[0])
            else:
                assert "不存在该特征码的token!" in reply
            assert committed(work / "data", LOGIN_UID) == sorted(login_expected)
            assert committed(work / "data") == sorted(expected)
            login_delete.append(dict(text=reply, rows=sorted(login_expected)))
        assert not attempts
    return dict(status="matched", cases=cases, login_delete=login_delete,
                http_attempts=attempts, lifecycle=lifecycle)


def compare_delete(native, loader):
    assert native["commit"] == loader["commit"] and native["snapshot"] == loader["snapshot"]
    assert loader["worker_origin"] == "frozen" and loader["worker_sha256"]
    assert native["status"] == loader["status"] == "matched" and len(native["cases"]) == 5
    assert native["cases"] == loader["cases"] and native["http_attempts"] == loader["http_attempts"] == []
    if "login_delete" not in native and "login_delete" not in loader:
        print("Five non-login delete replies and committed rows matched; login rows were not sampled.")
        return
    left, right = native["login_delete"], loader["login_delete"]
    assert len(left) == len(right) == 3 and left[0] == right[0]
    assert [r["text"] for r in left] == [r["text"] for r in right]
    assert [len(r["rows"]) for r in left] == [4, 1, 1]
    assert [len(r["rows"]) for r in right] == [4, 3, 3]
    print("Eight delete replies matched; the Loader preserved both other owners in the login case.")


def run_case(parser):
    if sys.argv[1:2] == ["compare"]:
        return compare_delete(*read_pair(parser, sys.argv[2:]))
    contract.run_case(parser, operations={"touch": touch, "delete": delete})
