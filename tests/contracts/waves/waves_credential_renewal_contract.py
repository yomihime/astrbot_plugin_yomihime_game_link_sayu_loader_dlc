"""Compare fixed Waves renewal against the frozen 48 model and controlled publisher.

Run with --profile waves --mode native, or --mode loader --expect-legacy
--worker ARCHIVE --worker-sha256 SHA --public-http-core CORE
--public-http-package PACKAGE --public-http-sha256 SHA. Both use --output FILE.
This stage observes the original API and persistence in real callback scopes.
The aiohttp boundary is a synthetic publisher; it does not issue host grants.
Use --local-model for a later worker to require rejection without a host
receipt. Use --core CORE --package ZIP --sha256 SHA --native ACCOUNT_ORACLE
--output FILE to verify protected delivery on a loopback publisher.
"""

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.accounts import upstream_account_contract as contract  # noqa: E402
from contracts.mys.fixture_role_ids import PRIMARY_ROLE, OTHER_ROLE, RAIL_ROLE, SECOND_BINDING_ROLE  # noqa: E402
from contracts.waves.waves_binding_cleanup_contract import databases  # noqa: E402

original_child = contract.child
OLD = "synthetic-renewal-before"
NEW = "synthetic-renewal-after"
PATH = "/aki/roleBox/requestToken"
FROZEN48_WAVES = "5548c0c649147380a9f714ae1569e9d3aad3875c35ad0daecfc5c0d8af533870"


def rows(work):
    result = {}
    for _, db in databases(work):
        cur = db.execute("SELECT * FROM WavesUser ORDER BY id")
        names = [f[0] for f in cur.description]
        for row in cur:
            data = dict(zip(names, row, strict=True))
            label = data["platform"]
            bat = data.pop("bat")
            assert label not in result
            result[label] = [
                sha256(json.dumps(data, sort_keys=True).encode()).hexdigest(),
                sha256((bat or "").encode()).hexdigest(),
            ]
    return result


async def child(key, mode, work, libraries, stack, lifecycle, *options):
    assert key == "waves"
    no_receipt = (
        mode == "loader"
        and sha256((work / "worker.pyz").read_bytes()).hexdigest() != FROZEN48_WAVES
    )
    original = getattr(contract, mode)
    cases, wire = {}, {}
    current = None
    waiting = asyncio.Event()
    active = None

    @asynccontextmanager
    async def backend(*args, **kwargs):
        async with original(*args, **kwargs) as (send, handlers):
            import aiohttp
            from gsuid_core.sv import SV
            from gsuid_core.utils.database.base_models import with_session

            model = next(
                m.WavesUser
                for n, m in sys.modules.items()
                if n.endswith(".utils.database.models") and hasattr(m, "WavesUser")
            )
            renderer = next(
                m
                for n, m in sys.modules.items()
                if n.endswith(".wutheringwaves_stamina.draw_waves_stamina")
            )
            api = renderer.waves_api
            service = SV("Synthetic private renewal differential", area="DIRECT")
            transport = aiohttp.ClientSession._request

            async def peer(session, verb, url, **opts):
                nonlocal active
                response = await transport(session, verb, url, **opts)
                if urlsplit(str(url)).path != PATH:
                    return response
                assert (
                    verb == "POST" and urlsplit(str(url)).hostname == "api.kurobbs.com"
                )
                hdr = {k.lower(): v for k, v in opts["headers"].items()}
                form = opts["data"]
                assert set(form) == {"serverId", "roleId"} and form[
                    "serverId"
                ] == api.get_server_id(form["roleId"])
                assert (
                    hdr["token"] == contract.SYNTHETIC
                    and hdr["did"] == contract.DEVICE
                    and hdr["b-at"] == ""
                )
                endpoint = urlsplit(str(url))
                assert (
                    endpoint.scheme == "https"
                    and not endpoint.query
                    and not opts.get("params")
                    and not opts.get("json")
                    and not opts.get("proxy")
                )
                assert set(hdr) == {
                    "token",
                    "did",
                    "b-at",
                    "source",
                    "user-agent",
                    "content-type",
                    "devcode",
                }
                # Observe where the unmodified upstream obtained the field. Never
                # construct or send a device identifier in this contract.
                prefix, separator, agent = hdr["devcode"].partition(", ")
                assert (
                    separator
                    and agent == hdr["user-agent"]
                    and hdr["devcode"] != hdr["did"]
                )
                assert prefix in ("192.0.2.1", "127.127.127.127")
                expected_role = {
                    "duplicate": OTHER_ROLE,
                    "cancel": SECOND_BINDING_ROLE,
                }.get(current, PRIMARY_ROLE)
                assert form["roleId"] == expected_role
                wire.setdefault(current, []).append(
                    {
                        "headers": sorted(hdr),
                        "form": sorted(form),
                        "device_matches_stored_row": True,
                        "token_matches_stored_row": True,
                        "server_matches_role": True,
                        "old_bat_header_empty": True,
                        "devcode_agent_matches": True,
                        "devcode_distinct_from_did": True,
                        "devcode_address_source": "controlled_public_reply"
                        if prefix == "192.0.2.1"
                        else "native_offline_default",
                        "selected_role_matches": True,
                    }
                )
                if current == "cancel":
                    active = asyncio.current_task()
                    waiting.set()
                    await asyncio.Future()
                payload = (
                    {"code": 200, "msg": "success", "data": {"accessToken": NEW}}
                    if current != "issuer_denied"
                    else {"code": 405, "msg": "synthetic rejection", "data": {}}
                )
                return type(response)(payload)

            @with_session
            async def seed(cls, session, user_id, bot_id, specimens):
                for label, role, bat, token in specimens:
                    session.add(
                        cls(
                            user_id=user_id,
                            bot_id=bot_id,
                            uid=role,
                            game_id=3,
                            cookie=token,
                            did=contract.DEVICE,
                            platform=label,
                            bat=bat,
                        )
                    )

            @service.on_prefix("batfixture", prefix=False, block=True)
            async def inspect_case(bot, ev):
                nonlocal current
                current = ev.text.strip()
                if current in {"seed", "foreign", "adapter"}:
                    records = {
                        "seed": [
                            ("single", PRIMARY_ROLE, OLD, contract.SYNTHETIC),
                            (
                                "cancelled",
                                SECOND_BINDING_ROLE,
                                OLD + "-cancel",
                                contract.SYNTHETIC,
                            ),
                            (
                                "duplicate-a",
                                OTHER_ROLE,
                                OLD + "-group",
                                contract.SYNTHETIC,
                            ),
                            (
                                "duplicate-b",
                                OTHER_ROLE,
                                OLD + "-group",
                                contract.SYNTHETIC,
                            ),
                        ],
                        "foreign": [
                            ("foreign", RAIL_ROLE, OLD + "-foreign", "fixture-foreign")
                        ],
                        "adapter": [
                            ("adapter", RAIL_ROLE, OLD + "-adapter", "fixture-adapter")
                        ],
                    }
                    await seed(model, ev.user_id, ev.bot_id, records[current])
                    await bot.send("seeded")
                    return
                before = rows(work)
                needle = OLD + (
                    {
                        "duplicate": "-group",
                        "missing": "-absent",
                        "cancel": "-cancel",
                    }.get(current, "")
                )
                guarded = api.refresh_bat_by_value(needle)
                canceller = None
                if current == "cancel":

                    async def cancel_at_issuer():
                        await asyncio.wait_for(waiting.wait(), 8)
                        active.cancel()

                    canceller = asyncio.create_task(cancel_at_issuer())
                try:
                    value = await guarded
                except (Exception, asyncio.CancelledError) as exc:
                    value = exc
                finally:
                    if canceller is not None:
                        await canceller
                after = rows(work)
                result = (
                    type(value).__name__
                    if isinstance(value, BaseException)
                    else "no_result"
                    if value is None
                    else "renewed"
                    if value == NEW
                    else "unexpected"
                )
                assert before.keys() == after.keys() and all(
                    before[k][0] == after[k][0] for k in before
                )
                changed = sorted(k for k in after if before[k] != after[k])
                assert all(
                    after[label][1] == sha256(NEW.encode()).hexdigest()
                    for label in changed
                )
                expect = {
                    "missing": "no_result",
                    "issuer_denied": "no_result",
                    "cancel": "CancelledError",
                }.get(current, "Unsupported" if no_receipt else "renewed")
                assert result == expect, (current, result, expect)
                if no_receipt and current in ("single", "duplicate"):
                    assert "receipt" in str(value)
                expected_changes = {
                    "single": ["single"],
                    "duplicate": ["duplicate-a", "duplicate-b"],
                }.get(current, [])
                assert changed == ([] if no_receipt else expected_changes)
                assert len(wire.get(current, [])) == (0 if current == "missing" else 1)
                cases[current] = dict(
                    result=result,
                    changed=changed,
                    full_other_columns_equal=True,
                    rows=len(after),
                )
                await bot.send("recorded")

            with patch.object(aiohttp.ClientSession, "_request", peer):
                yield send, handlers

    def scenarios(_):
        return [
            ("empty", "A", "batfixture missing"),
            ("seed", "A", "batfixture seed"),
            ("foreign", "B", "batfixture foreign"),
            ("credential_other_adapter", "A", "batfixture adapter"),
            ("denied", "A", "batfixture issuer_denied"),
            ("single", "A", "batfixture single"),
            ("duplicate", "A", "batfixture duplicate"),
            ("cancel", "A", "batfixture cancel"),
        ]

    with (
        patch.object(contract, mode, backend),
        patch.object(contract, "scenarios", scenarios),
    ):
        result = await original_child(
            key, mode, work, libraries, stack, lifecycle, *options
        )
    assert set(cases) == {
        "missing",
        "issuer_denied",
        "cancel",
        "single",
        "duplicate",
    }, [(r["case"], r.get("error"), r.get("parts")) for r in result["cases"]]
    return {
        "cases": cases,
        "wire": wire,
        "after_stop_rows": len(rows(work)),
        "requires_host_receipt": no_receipt,
        "controlled_aiohttp_only": True,
        "callback": "WavesApi.refresh_bat_by_value -> refresh_bat_token -> get_request_token -> WavesUser.update_data_by_data",
        "startup_shutdown": lifecycle["finished"],
    }


def check_publisher():
    """Use the real package command, SDK approval, loopback TLS and private DB."""
    import argparse
    from contextlib import closing
    from dataclasses import replace
    import sqlite3
    from tempfile import TemporaryDirectory

    from contracts.delivery.player_delivery_contract import add_paired_options, check
    from contracts.waves.waves_role_list_contract import PUBLISHER_AGENT, Scenario as RoleList

    parser = argparse.ArgumentParser()
    add_paired_options(parser)
    for name in ("native", "core", "package", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    args.profile, args.source = "waves", "sayu_waves_roles"

    class Scenario(RoleList):
        def player_policy(self, owner):
            policy = super().player_policy(owner)
            return replace(
                policy, path=PATH, delivery=replace(policy.delivery, session_path=PATH)
            )

        def external_peer(self, policy):
            from tests.fixtures.player_delivery import player_peer
            from tests.fixtures.player_session import RoleSessionPeer

            class Publisher(RoleSessionPeer):
                expected_user_agent = PUBLISHER_AGENT
                expected_host = "api.kurobbs.com"
                # The loopback resolver allows only the issuer and destination.
                # Original get_public_ip reaches its offline default.
                client_address = "127.127.127.127"
                region = self.region

                def __init__(self, *params):
                    super().__init__(*params)
                    self.roles.update({"91": PRIMARY_ROLE, "92": OTHER_ROLE})
                    self.known["91"] = (contract.SYNTHETIC, contract.DEVICE, ("3", "2"))
                    self.hold_session = False
                    self.deny_material = False
                    self.denied_material_requests = 0
                    self.session_arrived = asyncio.Event()

                async def issue(self, request):
                    if self.deny_material and (await request.json())["path"] == PATH:
                        from aiohttp import web

                        self.denied_material_requests += 1
                        raise web.HTTPForbidden()
                    return await super().issue(request)

                async def resource(self, request):
                    if request.path == PATH and self.hold_session:
                        self.release.clear()
                        self.session_arrived.set()
                    return await super().resource(request)

            return player_peer(policy, peer_class=Publisher)

        def stored(self, fields="uid,cookie,did,bat"):
            assert fields in {"uid,cookie,did,bat", "id,user_id,bot_id", "*"}
            records = []
            for path in self.profile.rglob("*.sqlite3"):
                with closing(
                    sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
                ) as db:
                    if db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='wavesuser'"
                    ).fetchone():
                        records.extend(
                            db.execute(f"SELECT {fields} FROM wavesuser ORDER BY id")
                        )
            return records

        async def observe(self, command, peer, binding, digest):
            text = next(
                t
                for key, _, t in contract.scenarios("waves")
                if key == "credential_add"
            )
            assert not self.stored()
            result = await command(text)
            session_value = peer.session_values.get("91")
            snapshot = self.stored()
            identity = self.stored("id,user_id,bot_id")
            before_all = self.stored("*")
            # Export only counts, registered endpoints, and equality observations.
            report = dict(
                package=digest,
                worker=binding[2],
                snapshot=binding[4],
                status=result.status.value,
                error=result.error.code.value if result.error else None,
                paths=[r["path"] for r in peer.requests],
                session_requests=sum(r["path"] == PATH for r in peer.requests),
                session_wire_headers_verified=any(
                    r.get("headers_match") is True
                    for r in peer.requests
                    if r["path"] == PATH
                ),
                minted=bool(session_value),
                rows=len(snapshot),
                row_matches=bool(session_value)
                and snapshot
                == [(PRIMARY_ROLE, contract.SYNTHETIC, contract.DEVICE, session_value)],
                result_contains_credential=any(
                    value and value in repr(result)
                    for value in (contract.SYNTHETIC, contract.DEVICE, session_value)
                ),
            )
            before = len(peer.requests)
            outsider = await command(text, "bob")
            report.update(
                other_owner_sent=len(peer.requests) - before,
                other_owner_error=outsider.status.value,
                other_owner_unchanged=before_all == self.stored("*"),
            )
            if not report["row_matches"]:
                return report
            again = await command(text)
            rotated = peer.session_values["91"]
            stable = self.stored()
            report["repeat_changes_existing_row"] = (
                again.status.value == "success"
                and session_value != rotated
                and identity == self.stored("id,user_id,bot_id")
                and stable
                == [(PRIMARY_ROLE, contract.SYNTHETIC, contract.DEVICE, rotated)]
            )
            full_stable = self.stored("*")
            peer.deny_material = True
            before = len(peer.requests)
            rejected = await command(text)
            report["issuer_rejection"] = {
                "material_denials": peer.denied_material_requests,
                "session_sends": sum(r["path"] == PATH for r in peer.requests[before:]),
                "status": rejected.status.value,
                "unchanged": self.stored("*") == full_stable,
            }
            peer.deny_material = False
            peer.hold_session = True
            before = len(peer.requests)
            request = asyncio.create_task(command(text))
            try:
                await asyncio.wait_for(peer.session_arrived.wait(), 15)
                request.cancel()
                try:
                    cancelled = await request
                    cancel_status = cancelled.status.value
                except asyncio.CancelledError:
                    cancel_status = "caller_cancelled"
            finally:
                peer.hold_session = False
                peer.release.set()
                if not request.done():
                    request.cancel()
                await asyncio.gather(request, return_exceptions=True)
            # A later root command waits through any retirement/reload. No
            # assumptions are made about cancellation at the external issuer.
            recovery = await command(
                "ww绑定 " + OTHER_ROLE, "bob", capability="account"
            )
            report["waiting_cancel"] = {
                "session_sends": sum(r["path"] == PATH for r in peer.requests[before:]),
                "status": cancel_status,
                "unchanged": self.stored("*") == full_stable,
                "next_binding_status": recovery.status.value,
            }
            return report

    with TemporaryDirectory(
        prefix="waves-session-", dir=args.output.resolve().parent
    ) as tmp:
        scenario = Scenario(Path(tmp), json.loads(args.native.read_bytes()))
        from zipfile import ZipFile
        import ast

        with ZipFile(args.package) as package:
            bindings = ast.literal_eval(
                ast.parse(package.read("packages/sayu_loader/sayu/runtime.py"))
                .body[0]
                .value
            )
        source = Path(bindings["waves"][3])
        assert sha256(source.read_bytes()).hexdigest() == bindings["waves"][4]
        with ZipFile(source) as game:
            module = ast.parse(
                game.read("XutheringWavesUID/XutheringWavesUID/utils/api/api.py")
            )
        scenario.region = next(
            ast.literal_eval(node.value)
            for node in module.body
            if isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "SERVER_ID"
        )
        report = asyncio.run(check(args, Path(tmp), scenario))
    report.update(core=args.core_commit, core_archive_sha256=args.core_archive_sha256)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")
    assert report["paths"] == ["/gamer/role/list"] * 2 + [PATH]
    assert (
        report["session_wire_headers_verified"]
        and report["row_matches"]
        and report["status"] == "success"
    ), report
    assert (
        not report["result_contains_credential"]
        and not report["other_owner_sent"]
        and report["other_owner_unchanged"]
    )
    assert (
        report["repeat_changes_existing_row"]
        and report["issuer_rejection"]["unchanged"]
        and report["issuer_rejection"]["status"] == "error"
        and report["issuer_rejection"]["material_denials"] >= 1
        and report["issuer_rejection"]["session_sends"] == 0
    )
    assert (
        report["waiting_cancel"]["unchanged"]
        and report["waiting_cancel"]["status"] != "success"
        and report["waiting_cancel"]["session_sends"] == 1
        and report["waiting_cancel"]["next_binding_status"] == "success"
    )


if __name__ == "__main__" and "--core" in sys.argv:
    check_publisher()
elif __name__ == "__main__":
    if (
        "--mode" in sys.argv
        and sys.argv[sys.argv.index("--mode") + 1] == "loader"
        and "--child" not in sys.argv
    ):
        if "--worker-sha256" not in sys.argv:
            raise SystemExit("provide the exact worker and its digest")
        if "--expect-legacy" in sys.argv:
            if sys.argv[sys.argv.index("--worker-sha256") + 1] != FROZEN48_WAVES:
                raise SystemExit("--expect-legacy requires the frozen 48 worker")
            sys.argv.remove("--expect-legacy")
        elif "--local-model" in sys.argv:
            sys.argv.remove("--local-model")
        else:
            raise SystemExit(
                "select --local-model for the transport-controlled ORM comparison, or --core for protected issuance"
            )
    if "--child" in sys.argv:
        # The original logs can include synthetic header/form values.
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
    contract.child = child
    contract.__file__ = __file__
    contract.main()
