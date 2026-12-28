"""Compare native account activity helpers and the worker against controlled services."""

import argparse
import asyncio
from contextlib import asynccontextmanager, closing, nullcontext
from hashlib import sha256
import inspect
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.accounts.account_refresh_contract import ACTOR, OTHER, BOT, VALID, consent_for_request  # noqa: E402
from contracts.support.reference import COMMIT, REFERENCE, copy_reference  # noqa: E402
from contracts.mys.fixture_role_ids import NOTE_DEVICE, NOTE_FP, PRIMARY_ROLE  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402


def digest(value):
    if not isinstance(value, str):
        value = json.dumps(value, separators=(",", ":"))
    return sha256(value.encode()).hexdigest()


ACCOUNT = "7000077"
FRESH = "yglc1_" + digest("renewed fixture")
CASES = (
    "already", "lookup_error", "expired", "challenge", "domestic", "overseas",
    "refresh_lookup", "refresh_post", "refused", "expired_twice", "malformed",
    "private", "group", "group_error",
)


class External:
    def __init__(self, case, game, uid):
        self.case, self.game, self.uid = case, game, uid
        self.calls = []
        self.counts = {}

    def respond(self, operation):
        count = self.counts[operation] = self.counts.get(operation, 0) + 1
        case = self.case
        if operation == "info":
            if case in ("lookup_error", "group_error"):
                return {"retcode": -52}
            if case == "malformed":
                return {"retcode": 0}
            if count == 1 and case in ("refresh_lookup", "refused", "expired_twice"):
                return {"retcode": 10001}
            signed = case in ("already", "refresh_lookup") or self.counts.get("home", 0) > 0
            data = {"is_sign": signed, "today": "2026-01-05", "total_sign_day": int(signed)}
        elif operation == "sign":
            if case in ("expired", "expired_twice") or (count == 1 and case == "refresh_post"):
                return {"retcode": -100}
            data = {"code": "ok"} if case == "overseas" else {"risk_code": 375 if case == "challenge" else 0}
        elif operation == "home":
            data = {"awards": [{"name": "fixture", "cnt": 4}]}
        else:
            raise AssertionError("unexpected activity target")
        return {"retcode": 0, "data": data}

    def exchange(self, consent):
        self.calls.append(["exchange", consent])
        return -100 if self.case == "refused" else 0

    def request(self, method, url, headers, params=None, body=None):
        from urllib.parse import urlsplit

        path = urlsplit(url).path
        op = path.rsplit("/", 1)[1]
        application = {k.lower(): v for k, v in headers.items()}
        credential = digest(application.pop("cookie"))
        signed = bool(application.pop("ds", None))
        projection = ["ds", sorted(application.items())]
        if method == "GET":
            query = dict(params)
            role, region = query.pop("uid", None), query.pop("region", None)
            assert (role == self.uid) == (op == "info")
            if not (role and signed):
                projection.append(["role-get-v1", bool(role), signed])
            self.calls.append([method, url, query, role, region, credential, digest(projection)])
        else:
            assert method == "POST" and op == "sign" and signed
            assert body["uid"] == self.uid
            self.calls.append([method, url, body, credential, digest(projection)])
        return self.respond(op)

    def native(self, method, url, **kw):
        if url.endswith("getCookieAccountInfoBySToken"):
            code = self.exchange(consent_for_request(method, url, **kw))
            result = {"retcode": code, "data": {"uid": ACCOUNT, "cookie_token": FRESH}}
        else:
            result = self.request(method, url, kw["headers"], kw["params"], kw["json"])

        class Response:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

            async def json(self):
                return result

        return Response()

    async def fetch_player(self, request, *, expected):
        import yomihime_game_link_sdk as sdk

        op = request.path.rsplit("/", 1)[1]
        territory = "os" if self.case == "overseas" else "cn"
        assert request.source_id == f"sayu_{self.game}_{op}_{territory}"
        assert expected.account_id == ACCOUNT and expected.role_id == self.uid
        assert request.method == "GET" and request.body is None
        host = "sg-public-api.hoyolab.com" if territory == "os" else "api-takumi.mihoyo.com"
        url = "https://" + host + request.path
        role = expected.role_id if op == "info" else None
        self.calls.append(["GET", url, dict(request.query), role, expected.region if role else None,
                           expected.credential_sha256, expected.application_sha256])
        return sdk.HttpResponse(200, {"Content-Type": "application/json"},
                                json.dumps(self.respond(op)).encode(), url)

    async def exchange_player_reference(self, source, *, kind, account_id, input_sha256):
        import yomihime_game_link_sdk as sdk

        assert (source, kind, account_id) == ("sayu_player_cn", "cookie", ACCOUNT)
        code = self.exchange(input_sha256)
        return sdk.PlayerExchangeResult(code, None if code else FRESH)

    def post(self, request):
        from httpx2 import Response

        # HTTP client defaults are not supplied by the application.
        headers = {k: v for k, v in request.headers.items() if k not in {
            "host", "content-length", "content-type", "connection", "accept", "accept-encoding",
        }}
        return Response(200, json=self.request(
            request.method, str(request.url), headers, body=json.loads(request.content)
        ))


@asynccontextmanager
async def service(mode, peer, *, allow_post=True):
    if mode == "native":
        from aiohttp import ClientSession

        with patch.object(ClientSession, "request", lambda _, *a, **k: peer.native(*a, **k)):
            yield
        return

    from httpx2 import MockTransport
    from player_http import player_scope
    from plugin_sign import sign_scope
    from sayu_loader.sayu.player_http import PlayerReads

    nonce = os.urandom(16).hex()
    module = "sayu" + peer.game
    host = PlayerReads(module, nonce, peer)
    read, write = os.pipe()
    tasks = []
    with os.fdopen(read, "rb") as incoming, os.fdopen(write, "wb", buffering=0) as outgoing:
        async def respond(frame):
            try:
                reply = await host.reply(frame)
                outgoing.write(json.dumps(reply).encode("ascii") + b"\n")
            except BaseException:
                outgoing.close()
                raise

        def send(frame):
            tasks.append(asyncio.create_task(respond(frame)))

        def approve(method, url, kind):
            assert method == "POST" and url.endswith("/sign")
            assert kind == ("os" if peer.case == "overseas" else "web")
            return "fixture-only"

        post = sign_scope(peer.uid, peer.game, MockTransport(peer.post), authorize=approve)
        with (
            patch.object(sys, "stdin", SimpleNamespace(buffer=incoming)),
            player_scope(module, nonce, send, ACTOR, BOT),
            post if allow_post else nullcontext(),
        ):
            try:
                yield
            finally:
                await asyncio.gather(*tasks)


@asynccontextmanager
async def activity_scope(scope, mode, peer, managed):
    with scope(managed=managed):
        async with service(mode, peer, allow_post=managed):
            yield


def inventory(name):
    table = {"bindings": "bindings", "users": "gsuser"}[name]
    for path in Path.cwd().joinpath("data").rglob("*.sqlite3"):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                yield from db.execute(f"SELECT * FROM {table}")


def identity(index, case):
    game = "gs" if case in ("domestic", "refresh_lookup", "refused", "malformed") else "sr"
    uid = str(int(PRIMARY_ROLE) + index)
    return game, "7" + uid[1:] if case == "overseas" else uid


async def observe(args):
    work = Path.cwd()
    sys.addaudithook(offline)
    runtime = None
    if args.mode == "native":
        sys.path.insert(0, str(work))
        from gsuid_core.utils.database import base_models as db

        await db.init_database()
        from gsuid_core.utils.database.startup import ensure_core_database_tables
        # The compatibility models register lazily on first import.
        from gsuid_core.utils.database.models import GsUID, GsUser

        assert GsUID.__table__.name == "gsuid"
        await ensure_core_database_tables()

        def scope(actor=ACTOR, *, managed=False):
            return nullcontext()
    else:
        sys.path[:0] = [str(args.archive), str(args.sdk), str(ROOT / "packages")]
        import yomihime_game_link_sdk as sdk
        import sayu_compat
        from game_profile import PACKAGE, PREFIX
        from plugin_bindings import binding_scope
        from plugin_runtime import PluginRuntime
        from service_settings import management_scope

        sys.modules["sayu_loader._api_v2"] = sdk
        data = work / "data"
        data.mkdir(exist_ok=True)
        sayu_compat.install(PACKAGE, PREFIX, data, source_root=work, runtime_mode="package")
        runtime = PluginRuntime(data, inventory_admins={(ACTOR, BOT)}, inventory_reader=inventory)
        runtime.install(work, PACKAGE)
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()

        def scope(actor=ACTOR, *, managed=False):
            return binding_scope(actor, BOT, True, writable=managed, preferences=True,
                                 uid_write=True, account_records=True)

    from gsuid_core.utils.database.models import GsUser
    from gsuid_core.utils.sign import sign

    async def state(uid, game):
        row = await GsUser.select_data_by_uid(uid, game)
        assert row is not None
        return [digest(row.cookie), row.status, row.stoken == VALID]

    results = {}
    try:
        with scope():
            if not args.reopen:
                results["parameters"] = {
                    name: list(inspect.signature(getattr(sign, name)).parameters)
                    for name in ("sign_in", "sign_error", "single_daily_sign", "daily_sign")
                }
                for uid, game in ((PRIMARY_ROLE, "gs"), (PRIMARY_ROLE, "sr"), (PRIMARY_ROLE, "pp"),
                                  ("bad", "sr"), ("", "gs"), (PRIMARY_ROLE, "other")):
                    try:
                        value = await sign.sign_in(uid, game)
                    except (ValueError, KeyError, IndexError) as exc:
                        value = type(exc).__name__
                    results[uid + "-" + game] = value
                with scope(managed=True), runtime.enumeration.delivery() if runtime else nullcontext():
                    results["empty_batch"] = await sign.daily_sign("sr")
            for index, case in enumerate(CASES):
                game, uid = identity(index, case)
                if args.reopen:
                    results[case] = await state(uid, game)
                    continue
                values = {GsUser.get_gameid_name(game): uid,
                          "region" if game == "gs" else "sr_region":
                          "cn_gf01" if game == "gs" else
                          ("prod_official_euro" if case == "overseas" else "prod_gf_cn")}
                has_session = case in ("refresh_lookup", "refresh_post", "refused", "expired_twice")
                if case == "already":
                    values["sr_sign_switch"] = "on"
                await GsUser.full_insert_data(
                    user_id=ACTOR, bot_id=BOT, mys_id=ACCOUNT, cookie="fixture-cookie",
                    stoken=VALID if has_session else None, device_id=NOTE_DEVICE, fp=NOTE_FP, **values,
                )
                before = await state(uid, game)
                peer = External(case, game, uid)
                # Ordinary requests retain only the private account capabilities
                # issued in entry.py, including during a rejected token exchange.
                needs_post = case not in {
                    "refresh_lookup", "refused", "already", "lookup_error", "group_error", "malformed",
                }
                async with activity_scope(scope, args.mode, peer, needs_post):
                    if case in ("group", "group_error", "private"):
                        private, groups = {}, {}
                        await sign.single_daily_sign(BOT, uid, "on" if case == "private" else "room",
                                                     ACTOR, game, private, groups)
                        msg = private[ACTOR][0]["msg"] if private else groups["room"]["push_message"]
                        outcome = [len(private), len(groups), [(part.type, part.data) for part in msg],
                                   groups and [groups["room"][k] for k in ("success", "failed")]]
                    elif case == "malformed":
                        try:
                            await sign.sign_in(uid, game)
                        except KeyError as exc:
                            outcome = ["KeyError", str(exc)]
                        else:
                            raise AssertionError("malformed response was accepted")
                    else:
                        outcome = await sign.sign_in(uid, game)
                after = await state(uid, game)
                if case in ("expired", "refused", "expired_twice"):
                    assert after[1] == "error"
                if case in ("refresh_lookup", "refresh_post", "expired_twice"):
                    assert before[0] != after[0]
                assert sum(op[0] == "exchange" for op in peer.calls) == int(has_session)
                results[case] = {"result": outcome, "calls": peer.calls, "state": after}
                if case == "already":
                    batch = External(case, game, uid)
                    async with activity_scope(scope, args.mode, batch, True):
                        with runtime.enumeration.delivery() if runtime else nullcontext():
                            summary = await sign.daily_sign(game)
                    assert not summary["group_msg_dict"]
                    message, = summary["private_msg_dict"][ACTOR]
                    assert message["bot_id"] == BOT and len(batch.calls) == 1
                    results["batch"] = {
                        "messages": [[part.type, part.data] for part in message["messages"]],
                        "calls": batch.calls,
                    }
        if runtime:
            from port_errors import Unsupported

            game, uid = identity(0, CASES[0])
            with scope(OTHER):
                assert await GsUser.select_data_by_uid(uid, game) is None
                assert await sign.mys_api.get_ck(uid, "OWNER", game) is None
            with scope():
                peer = External("domestic", game, uid)
                async with service(args.mode, peer, allow_post=False):
                    try:
                        await sign.mys_api.mys_sign(uid, game)
                    except Unsupported:
                        pass
                    else:
                        raise AssertionError("ungranted activity change")
                    assert not peer.calls
            with scope(managed=True):
                from plugin_enumeration import EnumerationUnavailable
                try:
                    await sign.daily_sign(game)
                except EnumerationUnavailable:
                    pass
                else:
                    raise AssertionError("daily activity used ungranted inventory")
    finally:
        if runtime:
            await runtime.stop()
            from port_errors import Unsupported

            try:
                await sign.sign_in(PRIMARY_ROLE, "sr")
            except Unsupported:
                pass
            else:
                raise AssertionError("retired account helper entered a new operation")
        else:
            await db.engine.dispose()
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("native", "loader"))
    parser.add_argument("--reopen", action="store_true")
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--sdk", type=Path, required=True)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.mode:
        report = asyncio.run(observe(args))
    else:
        report = {"reference": COMMIT}
        with tempfile.TemporaryDirectory(prefix="sayu-sign-") as temp:
            if args.archive:
                archive = args.archive.resolve()
                if sha256(archive.read_bytes()).hexdigest() != args.sha256:
                    parser.error("worker digest mismatch")
            else:
                from build_local import worker_archive

                archive = Path(temp) / "worker.pyz"
                archive.write_bytes(worker_archive({"package": "Fixture", "prefix": "fx"}, offline=True))
            report["worker_sha256"] = sha256(archive.read_bytes()).hexdigest()
            for mode in ("native", "loader"):
                work = Path(temp) / mode
                work.mkdir()
                if mode == "native":
                    report["manifest"] = copy_reference(args.reference.resolve(), work)
                report[mode] = {}
                for phase in ("first", "reopen"):
                    output = work / "result.json"
                    subprocess.run(
                        [
                            sys.executable if mode == "native" else str(args.loader_python.resolve()),
                            "-IB", "-X", "utf8", __file__, "--mode", mode, "--archive", str(archive),
                            "--output", str(output), "--sdk", str(args.sdk.resolve()),
                            *(["--reopen"] if phase == "reopen" else []),
                        ],
                        cwd=work, timeout=180, check=True,
                        env={**os.environ, "HOME": str(work), "USERPROFILE": str(work)},
                    )
                    report[mode][phase] = json.loads(output.read_bytes())
                for case in CASES:
                    assert report[mode]["first"][case]["state"] == report[mode]["reopen"][case], case
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
        if report["native"] != report["loader"]:
            raise AssertionError("account activity differs from native")
        assert "签到失败!" in report["loader"]["first"][PRIMARY_ROLE + "-sr"]
        return
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
