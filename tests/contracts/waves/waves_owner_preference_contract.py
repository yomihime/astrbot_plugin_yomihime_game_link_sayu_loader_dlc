"""Run the pinned Waves personal UID-display callbacks across three fresh processes.

Use the upstream_account_contract native/loader CLI, then compare the two JSON
receipts with "compare NATIVE LOADER". No login credentials or live services.
"""

from contextlib import closing
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.accounts import upstream_account_contract as contract

UID = "100000098"
MASK = "10****98"
OWNERS = (("A", "onebot"), ("B", "onebot"), ("A", "other"))


def committed(work):
    result = {}
    for path in (work / "data").rglob("*"):
        if path.suffix not in (".sqlite3", ".db"):
            continue
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE lower(name)='wavesuser'"
            ).fetchone():
                continue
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


def offline_startup(stack):
    import httpx
    import httpx2

    for client in (httpx, httpx2):

        def respond(self, request, library=client):
            return library.Response(503, request=request)

        async def respond_async(self, request, respond=respond):
            return respond(self, request)

        stack.enter_context(
            patch.object(client.HTTPTransport, "handle_request", respond)
        )
        stack.enter_context(
            patch.object(
                client.AsyncHTTPTransport, "handle_async_request", respond_async
            )
        )


async def child(key, mode, work, libraries, stack, lifecycle, *_):
    phase = int(os.environ["WAVES_PREF_FIXTURE_PHASE"])
    if mode == "loader":
        lifecycle["resource_broker"] = contract.install_loader_io(stack, work)
    else:
        runpy.run_path(str(contract.ROOT / "worker/worker_storage.py"))[
            "install_write_guard"
        ](work, work / "data")
    sys.addaudithook(contract.offline)
    offline_startup(stack)
    runtime = (
        contract.loader(work, key, lifecycle)
        if mode == "loader"
        else contract.native(work, contract.LOCK[key]["package"], libraries, lifecycle)
    )
    before = committed(work)
    cases, attempts = [], []
    async with runtime as (send, handlers):
        import aiohttp
        import httpx
        import httpx2
        from gsuid_core.sv import SV
        from gsuid_core.utils.database.base_models import with_session

        assert all(
            any(h.endswith(name) for h in handlers)
            for name in (".send_config_ev", ".send_waves_bind_uid_msg")
        )
        model = next(
            m.WavesUser
            for k, m in sys.modules.items()
            if k.endswith(".utils.database.models") and hasattr(m, "WavesUser")
        )
        setup = SV("Synthetic empty Waves profile row", area="DIRECT")

        @with_session
        async def insert(cls, session, actor, adapter):
            session.add(
                cls(
                    user_id=actor,
                    bot_id=adapter,
                    uid=UID,
                    game_id=3,
                    cookie="",
                    is_login=False,
                )
            )

        @setup.on_fullmatch("seedlocalpref", prefix=False, block=True)
        async def seed(bot, ev):
            assert phase == 1 and (ev.user_id, ev.bot_id) in OWNERS
            await insert(model, ev.user_id, ev.bot_id)
            await bot.send("seeded")

        def unexpected(*args, **kwargs):
            attempts.append("HTTP")
            raise AssertionError("unexpected HTTP during personal preference scenario")

        for target, name in (
            (aiohttp.ClientSession, "_request"),
            (httpx.Client, "send"),
            (httpx.AsyncClient, "send"),
            (httpx2.Client, "send"),
            (httpx2.AsyncClient, "send"),
        ):
            stack.enter_context(patch.object(target, name, unexpected))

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


def generations(script=__file__, phase_env="WAVES_PREF_FIXTURE_PHASE", count=3):
    path = Path(sys.argv[sys.argv.index("--output") + 1])
    phases = []
    for phase in range(1, count + 1):
        intermediate = path.with_name(f"{path.stem}-{phase}.json")
        args = sys.argv[1:].copy()
        args[args.index("--output") + 1] = str(intermediate)
        ret = subprocess.run(
            [sys.executable, "-IB", "-X", "utf8", script, *args],
            env={**os.environ, phase_env: str(phase)},
        )
        phases.append(
            json.loads(intermediate.read_bytes())
            if intermediate.exists()
            else {"exit": ret.returncode}
        )
        path.write_text(
            json.dumps({"phases": phases}, ensure_ascii=False), encoding="utf8"
        )
        if ret.returncode:
            raise SystemExit(ret.returncode)


def compare(native, loader, *, known_projection=False):
    assert (
        native["snapshot"] == loader["snapshot"]
        and native["commit"] == loader["commit"]
    )
    assert loader["worker_origin"] == "frozen"
    for receipt in (native, loader):
        phases = receipt["phases"]
        assert len(phases) == len({p["pid"] for p in phases}) == 3
        states = {"A/onebot": "on", "B/onebot": "", "A/other": ""}
        assert (
            phases[0]["before"] == {}
            and phases[0]["after"] == phases[1]["before"] == states
        )
        states["A/onebot"] = "off"
        assert phases[1]["after"] == phases[2]["before"] == phases[2]["after"] == states
        for phase in phases:
            assert (
                phase["http_attempts"] == [] and phase["lifecycle"]["scheduler_stopped"]
            )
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
    comparison = []
    for first, second in zip(native["phases"], loader["phases"], strict=True):
        for original, actual in zip(first["cases"], second["cases"], strict=True):
            original_state = {k: v for k, v in original.items() if k != "parts"}
            actual_state = {k: v for k, v in actual.items() if k != "parts"}
            assert original_state == actual_state
            if original["parts"] == actual["parts"]:
                continue
            assert original["input"] == "ww查看" and len(original["parts"]) == 1
            assert actual["parts"] == [*original["parts"], {"text": "ww切换" + UID}]
            comparison.append(
                (
                    first["phase"],
                    actual["state"][actual["actor"] + "/" + actual["adapter"]],
                )
            )
    if known_projection:
        assert (
            len(comparison) == 12 and sum(pref == "on" for _, pref in comparison) == 2
        )
        print(
            "Reproduced all 12 frozen-30 view differences, including two hidden UID disclosures "
            "to the same private requester. All committed rows and primary texts matched."
        )
    else:
        assert not comparison, (
            "Unexpected raw switch button/action text appended to a UID list"
        )
        print(
            "Three fresh processes per side matched for committed settings and all response parts."
        )


if __name__ == "__main__":
    if sys.argv[1] in ("compare", "diagnose-frozen-30"):
        compare(
            *(json.loads(Path(p).read_bytes()) for p in sys.argv[2:]),
            known_projection=sys.argv[1] == "diagnose-frozen-30",
        )
    elif "--child" in sys.argv and "WAVES_PREF_FIXTURE_PHASE" not in os.environ:
        generations()
    else:
        contract.__file__ = __file__
        contract.child = child
        contract.main()
