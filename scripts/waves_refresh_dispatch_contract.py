"""Exercise the original Waves refresh methods inside a granted private command.

The original account enrollment creates the first row. The additional private
SV uses the active worker's mapped model to make a duplicate or mixed fixture.
No host scope, worker receipt, credential digest or refresh response is minted
by this test callback.

Use --profile waves --mode native --output FILE with the reference interpreter.
Use --core CORE --native NATIVE_ACCOUNT_RECEIPT --package ZIP --sha256 SHA
--output FILE with the integration interpreter for the approved command.
The SDK run uses a loopback issuer. Both runs use empty private databases.
"""

import argparse
import ast
import asyncio
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixture_role_ids import PRIMARY_ROLE  # noqa: E402


def register():
    from gsuid_core.sv import SV
    from gsuid_core.utils.database.base_models import with_session

    model = next(
        m.WavesUser
        for n, m in sys.modules.items()
        if n.endswith(".utils.database.models") and hasattr(m, "WavesUser")
    )
    api = next(
        m.waves_api
        for n, m in sys.modules.items()
        if n.endswith(".wutheringwaves_stamina.draw_waves_stamina")
    )
    service = SV("Private refresh conformance", area="DIRECT")

    @with_session
    async def add(cls, session, data):
        session.add(cls(**data))

    @service.on_prefix("refreshfixture", prefix=False, block=True)
    async def fixture(bot, ev):
        op = ev.text.strip()
        row = await model.select_waves_user(PRIMARY_ROLE, ev.user_id, ev.bot_id, 3)
        if row is None:
            await bot.send("no row")
        elif op in ("duplicate", "mixed"):
            data = row.model_dump(exclude={"id"})
            data["platform"] = "fixture-" + op
            if op == "mixed":
                data["cookie"] = "synthetic-unrelated-credential"
            await add(model, data)
            await bot.send("prepared")
        elif op == "value":
            updated = await api.refresh_bat_by_value(row.bat)
            await bot.send("renewed" if updated else "no result")
        elif op == "row":
            updated = await api.refresh_bat_token(row)
            await bot.send("renewed" if updated else "no result")


def worker(archive, source, data):
    from player_delivery_contract import offline_worker

    def ready(frame, event, arg):
        if (
            event == "call"
            and frame.f_globals.get("__name__") == "__main__"
            and frame.f_code.co_name == "send"
            and frame.f_locals["message"].get("ready") is True
        ):
            sys.setprofile(None)
            register()

    sys.setprofile(ready)
    try:
        offline_worker(archive, source, data)
    finally:
        sys.setprofile(None)


def stored(root):
    result = []
    for path in sorted((*root.rglob("*.sqlite3"), *root.rglob("*.db"))):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='wavesuser'"
            ).fetchone():
                db.row_factory = sqlite3.Row
                result.extend(
                    dict(r) for r in db.execute("SELECT * FROM wavesuser ORDER BY id")
                )
    return result


def non_session_fields(row):
    return {name: value for name, value in row.items() if name != "bat"}


def native_control():
    """Run the same private test service through the fixed native bot dispatcher."""
    from contextlib import asynccontextmanager
    from unittest.mock import patch
    from urllib.parse import urlsplit

    import upstream_account_contract as contract

    original_child = contract.child
    native = contract.native
    enrollment = next(
        t for k, _, t in contract.scenarios("waves") if k == "credential_add"
    )
    steps = [
        ("enroll", "A", enrollment),
        ("outsider", "B", "refreshfixture value"),
        ("duplicate", "A", "refreshfixture duplicate"),
        ("value", "A", "refreshfixture value"),
        ("row", "A", "refreshfixture row"),
        ("cancel", "A", "refreshfixture value"),
    ]

    async def child(key, mode, work, *args):
        assert key == "waves" and mode == "native"
        facts = {}

        @asynccontextmanager
        async def backend(*a, **kw):
            async with native(*a, **kw) as (original_send, handlers):
                import aiohttp

                register()
                transport = aiohttp.ClientSession._request
                active, target, sent = None, None, []
                waiting = asyncio.Event()

                async def external(session, method, url, **kwargs):
                    nonlocal target
                    response = await transport(session, method, url, **kwargs)
                    destination = urlsplit(str(url))
                    if destination.path != "/aki/roleBox/requestToken":
                        return response
                    assert (
                        method == "POST" and destination.hostname == "api.kurobbs.com"
                    )
                    assert kwargs["data"]["roleId"] == PRIMARY_ROLE
                    assert kwargs["headers"]["token"] == contract.SYNTHETIC
                    sent.append(destination.path)
                    if active == "cancel":
                        target = asyncio.current_task()
                        waiting.set()
                        await asyncio.Future()
                    return type(response)(
                        {"code": 200, "data": {"accessToken": "test-session-" + active}}
                    )

                async def send(actor, text, n, adapter):
                    nonlocal active
                    active = steps[n][0]
                    send.diagnostics = []
                    sent.clear()
                    before = stored(work / "data")

                    async def stop():
                        await asyncio.wait_for(waiting.wait(), 10)
                        target.cancel()

                    cancel = asyncio.create_task(stop()) if active == "cancel" else None
                    try:
                        result = await original_send(actor, text, n, adapter)
                    except asyncio.CancelledError:
                        assert active == "cancel"
                        result = []
                    finally:
                        if cancel:
                            await cancel
                    after = stored(work / "data")
                    facts[active] = dict(
                        rows=len(after),
                        changed=sum(
                            x["bat"] != y["bat"] for x, y in zip(before, after)
                        ),
                        unchanged=before == after,
                        other_fields_equal=list(map(non_session_fields, before))
                        == list(map(non_session_fields, after[: len(before)])),
                        session_requests=len(sent),
                        issuer_values_match=bool(after)
                        and all(r["bat"] == "test-session-" + active for r in after),
                    )
                    return result

                with patch.object(aiohttp.ClientSession, "_request", external):
                    yield send, handlers

        with (
            patch.object(contract, "native", backend),
            patch.object(contract, "scenarios", lambda _: steps),
        ):
            await original_child(key, mode, work, *args)
        assert set(facts) == {i[0] for i in steps}, list(facts)
        for name in ("enroll", "value", "row"):
            assert (
                facts[name]["issuer_values_match"]
                and facts[name]["session_requests"] == 1
            ), (name, facts[name])
        for name in ("value", "row"):
            assert (
                facts[name]["rows"] == facts[name]["changed"] == 2
                and facts[name]["other_fields_equal"]
            )
        for name, count in (("outsider", 0), ("cancel", 1)):
            assert facts[name]["unchanged"] and facts[name]["session_requests"] == count
        return dict(facts=facts, reference=contract.REFERENCE_COMMIT)

    if "--child" in sys.argv:
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
    contract.__file__ = __file__
    contract.child = child
    contract.main()


def main():
    from player_delivery_contract import check
    from waves_role_list_contract import PUBLISHER_AGENT, Scenario as RoleList
    import upstream_account_contract as native

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "native", "package", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    args.profile, args.source = "waves", "sayu_waves_roles"
    assert sha256(args.package.read_bytes()).hexdigest() == args.sha256
    with ZipFile(args.package) as z:
        b = ast.literal_eval(
            ast.parse(z.read("packages/sayu_loader/sayu/runtime.py")).body[0].value
        )["waves"]
    assert sha256(Path(b[3]).read_bytes()).hexdigest() == b[4]
    with ZipFile(b[3]) as z:
        src = ast.parse(z.read("XutheringWavesUID/XutheringWavesUID/utils/api/api.py"))
    selected_region = next(
        ast.literal_eval(n.value)
        for n in src.body
        if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "SERVER_ID"
    )

    class Scenario(RoleList):
        worker_script = __file__

        def player_policy(self, owner):
            policy = super().player_policy(owner)
            path = "/aki/roleBox/requestToken"
            return replace(
                policy, path=path, delivery=replace(policy.delivery, session_path=path)
            )

        def external_peer(self, policy):
            from tests.fixtures.player_delivery import player_peer
            from tests.fixtures.player_session import RoleSessionPeer

            class Publisher(RoleSessionPeer):
                region = selected_region
                expected_host = "api.kurobbs.com"
                expected_user_agent = PUBLISHER_AGENT
                client_address = "127.127.127.127"

                def __init__(self, *args):
                    super().__init__(*args)
                    self.roles["91"] = PRIMARY_ROLE
                    self.known["91"] = (native.SYNTHETIC, native.DEVICE, ("3", "2"))

            return player_peer(policy, peer_class=Publisher)

        async def observe(self, command, peer, binding, digest):
            facts = {}
            for op in (
                "enroll",
                "outsider",
                "duplicate",
                "value",
                "row",
                "cancel",
                "mixed",
                "reject",
            ):
                before = stored(self.profile)
                sent = len(peer.requests)
                if op == "enroll":
                    msg = next(
                        t
                        for k, _, t in native.scenarios("waves")
                        if k == "credential_add"
                    )
                    result = await command(msg)
                elif op == "cancel":
                    peer.received.clear()
                    peer.release.clear()
                    task = asyncio.create_task(command("refreshfixture value"))
                    try:
                        await asyncio.wait_for(peer.received.wait(), 15)
                        task.cancel()
                        (value,) = await asyncio.gather(task, return_exceptions=True)
                        assert isinstance(value, asyncio.CancelledError)
                    finally:
                        peer.release.set()
                        if not task.done():
                            task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                    result = None
                else:
                    action = {"reject": "row", "outsider": "value"}.get(op, op)
                    result = await command(
                        "refreshfixture " + action,
                        "bob" if op == "outsider" else "alice",
                        capability="account"
                        if op in ("duplicate", "mixed")
                        else self.capability,
                    )
                now = stored(self.profile)
                facts[op] = dict(
                    rows=len(now),
                    status=result.status.value if result else "cancelled",
                    error=result.error.code.value if result and result.error else None,
                    requests=[r["path"] for r in peer.requests[sent:]],
                    changed=sum(a["bat"] != b["bat"] for a, b in zip(before, now)),
                    all_rows_unchanged=before == now,
                    existing_other_fields_equal=list(map(non_session_fields, before))
                    == list(map(non_session_fields, now[: len(before)])),
                    all_values_match_issuer=bool(now)
                    and all(r["bat"] == peer.session_values.get("91") for r in now),
                )
                if op == "enroll" and not now:
                    break
            return dict(
                package=digest, worker=binding[2], snapshot=binding[4], facts=facts
            )

    with TemporaryDirectory(dir=args.output.resolve().parent) as tmp:
        instance = Scenario(Path(tmp), json.loads(args.native.read_bytes()))
        report = asyncio.run(check(args, Path(tmp), instance))
    args.output.write_text(json.dumps(report, indent=2), "utf8")
    f = report["facts"]
    assert len(f["enroll"]["requests"]) == 3 and f["enroll"]["all_values_match_issuer"]
    assert not f["outsider"]["requests"] and f["outsider"]["all_rows_unchanged"]
    assert f["duplicate"]["rows"] == 2 and f["mixed"]["rows"] == 3
    assert all(
        f[op]["status"] == "success"
        and f[op]["existing_other_fields_equal"]
        and not f[op]["requests"]
        for op in ("duplicate", "mixed", "outsider")
    )
    for op in ("value", "row"):
        assert (
            f[op]["status"] == "success"
            and f[op]["changed"] == 2
            and f[op]["all_values_match_issuer"]
        )
    for op in ("value", "row", "cancel", "reject"):
        assert (
            f[op]["requests"] == ["/aki/roleBox/requestToken"]
            and f[op]["existing_other_fields_equal"]
        )
    assert (
        f["cancel"]["all_rows_unchanged"]
        and f["reject"]["all_rows_unchanged"]
        and f["reject"]["status"] == "error"
        and f["reject"]["error"] == "unsupported"
    )


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker-child"]:
        worker(*sys.argv[2:])
    elif "--mode" in sys.argv:
        native_control()
    else:
        main()
