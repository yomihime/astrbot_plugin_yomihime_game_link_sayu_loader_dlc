"""Exercise original launcher role metadata methods through real account callbacks.

Pass a frozen Waves worker via the standard upstream_account_contract CLI.
The fixture supplies local synthetic metadata only, without performing login.
"""

import importlib
import json
from pathlib import Path
import runpy
import sys
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.accounts import upstream_account_contract as contract
from contracts.waves.waves_owner_preference_contract import offline_startup

UID = "200000097"


async def child(key, mode, work, libraries, stack, lifecycle, *_):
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
    cases, attempts = [], []
    async with backend as (send, handlers):
        import aiohttp
        import httpx
        import httpx2
        from gsuid_core.sv import SV

        name = next(
            key
            for key in sys.modules
            if key.endswith(".wutheringwaves_user.login_succ")
        )
        module = importlib.import_module(name)
        model = module.WavesUserSdk
        service = SV("Synthetic local role metadata", area="DIRECT")

        def unexpected(*args, **kwargs):
            attempts.append("HTTP")
            raise AssertionError("local role metadata callback required network")

        for owner, attr in (
            (aiohttp.ClientSession, "_request"),
            (httpx.Client, "send"),
            (httpx.AsyncClient, "send"),
            (httpx2.Client, "send"),
            (httpx2.AsyncClient, "send"),
        ):
            stack.enter_context(patch.object(owner, attr, unexpected))

        @service.on_prefix("rolefixture", prefix=False, block=True)
        async def command(bot, ev):
            action = ev.text.strip()
            user, adapter = ev.user_id, ev.bot_id
            try:
                if action.startswith("put "):
                    value = await model.upsert(user, adapter, UID, action.split()[1])
                elif action == "set clock":
                    value = await model.update_bat_expires_at(
                        user, adapter, UID, 1987654321
                    )
                elif action == "clear clock":
                    value = await model.update_bat_expires_at(user, adapter, UID, None)
                elif action == "read":
                    row = await model.select_record(user, adapter, UID)
                    value = [row.region, row.bat_expires_at] if row else None
                elif action == "delete":
                    value = await model.delete_record(user, adapter, UID)
                elif action == "display":
                    record = module.WavesUser(user_id=user, bot_id=adapter, uid=UID)
                    await module.login_success_msg(bot, ev, record, role_name="Fixture")
                    return
                else:
                    raise AssertionError(action)
            except Exception as exc:
                await bot.send("error:" + type(exc).__name__)
            else:
                await bot.send(json.dumps(value))

        a, b, other = ("A", "onebot"), ("B", "onebot"), ("A", "other")
        sequence = [
            (a, "read"),
            (a, "put EU"),
            (a, "set clock"),
            (a, "read"),
            (a, "display"),
            (b, "read"),
            (other, "read"),
            (b, "put SEA"),
            (other, "put HMT"),
            (a, "put ASIA"),
            (a, "display"),
            (a, "read"),
            (b, "read"),
            (other, "read"),
            (a, "clear clock"),
            (a, "read"),
            (a, "delete"),
            (a, "delete"),
            (a, "read"),
            (b, "read"),
            (other, "read"),
        ]
        for i, ((actor, adapter), action) in enumerate(sequence):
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


def compare(native, loader):
    assert (
        native["snapshot"] == loader["snapshot"]
        and native["commit"] == loader["commit"]
    )
    expect = [
        None,
        True,
        None,
        ["EU", 1987654321],
        "EU",
        None,
        None,
        True,
        True,
        False,
        "ASIA",
        ["ASIA", 1987654321],
        ["SEA", None],
        ["HMT", None],
        None,
        ["ASIA", None],
        1,
        0,
        None,
        ["SEA", None],
        ["HMT", None],
    ]
    for i, (case, value) in enumerate(zip(native["cases"], expect, strict=True)):
        text = case["parts"][0]["text"]
        if case["action"] == "display":
            assert f"（{value} 服）" in text and UID in text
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


if __name__ == "__main__":
    if sys.argv[1] == "compare":
        compare(*(json.loads(Path(p).read_bytes()) for p in sys.argv[2:]))
    else:
        contract.__file__ = __file__
        contract.child = child
        contract.main()
