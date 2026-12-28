"""Compare the original Waves credential delete for both stored login states."""

import json
from contextlib import closing
from pathlib import Path
import runpy
import sqlite3
import sys
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.accounts import upstream_account_contract as contract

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


async def child(key, mode, work, libraries, stack, lifecycle, *_):
    if mode == "loader":
        lifecycle["resource_broker"] = contract.install_loader_io(stack, work)
    else:
        runpy.run_path(str(contract.ROOT / "worker/worker_storage.py"))["install_write_guard"](
            work, work / "data"
        )
    sys.addaudithook(contract.offline)
    import httpx
    import httpx2

    for client in (httpx, httpx2):
        def offline_response(self, request, implementation=client):
            return implementation.Response(503, request=request)

        async def offline_async(self, request, respond=offline_response):
            return respond(self, request)

        stack.enter_context(patch.object(client.HTTPTransport, "handle_request", offline_response))
        stack.enter_context(patch.object(client.AsyncHTTPTransport, "handle_async_request", offline_async))
    backend = (
        contract.loader(work, key, lifecycle) if mode == "loader" else
        contract.native(work, contract.LOCK[key]["package"], libraries, lifecycle)
    )
    async with backend as (send, handlers):
        import aiohttp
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


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "compare":
        native, loader = (json.loads(Path(x).read_bytes()) for x in sys.argv[2:])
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
        return
    contract.__file__ = __file__
    contract.child = child
    contract.main()


if __name__ == "__main__":
    main()
