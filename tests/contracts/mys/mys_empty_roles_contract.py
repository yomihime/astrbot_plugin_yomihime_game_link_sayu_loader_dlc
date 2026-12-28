"""Compare empty publisher roles at the native and packaged cookie manager APIs offline."""

import argparse
import asyncio
import base64
from contextlib import closing, contextmanager, nullcontext
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.accounts.account_refresh_contract import ACTOR, BOT, UID, VALID, consent_for_request
from contracts.support.reference import COMMIT, REFERENCE, copy_reference
from contracts.support.native_contract import offline

ACCOUNT = "7000077"
COOKIE = "yglc1_" + "a" * 64
# Use distinct direct and exchanged cookies so native's role cache does not
# suppress the second publisher request on refresh.
INPUT = f"account_id={ACCOUNT};cookie_token=yglc1_" + "b" * 64
EMPTY = {"retcode": 0, "data": {"list": []}}
SAFE = "你的米游社账号尚未绑定游戏账号,请前往米游社操作！"


def snapshot():
    rows = {}
    for path in (Path.cwd() / "data").rglob("*"):
        if path.suffix not in (".db", ".sqlite", ".sqlite3"):
            continue
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            for name in ("gsuser", "gsbind", "bindings", "gsuid", "gscache"):
                if db.execute("SELECT 1 FROM sqlite_master WHERE lower(name)=?", (name,)).fetchone():
                    rows[path, name] = db.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall()
    assert sum(len(v) for (_, k), v in rows.items() if k == "gsuser") == 1
    assert sum(len(v) for (_, k), v in rows.items() if k in ("gsbind", "bindings")) == 1
    return rows


@contextmanager
def publisher(loader, calls, consent, payload=EMPTY):
    if loader:
        from game_profile import MODULE_ROUTE
        from player_http import player_scope

        stdin = SimpleNamespace()

        def send(frame):
            assert frame["account_id"] == ACCOUNT
            reply = {k: frame[k] for k in ("seq", "invocation")}
            if "player_reference" in frame:
                assert frame["player_reference"] == "sayu_player_cn" and frame["kind"] == "cookie"
                assert frame["credential_sha256"] == consent[0]
                calls.append("exchange")
                reply.update(source=frame["player_reference"], code=0, reference=COOKIE)
            else:
                assert frame["player_get"] == "sayu_record_card_cn"
                calls.append("roles")
                body = base64.b64encode(json.dumps(payload).encode()).decode()
                reply.update(source=frame["player_get"], body=body)
            stdin.buffer = io.BytesIO(json.dumps(reply).encode() + b"\n")

        with patch.object(sys, "stdin", stdin), player_scope(MODULE_ROUTE, os.urandom(16).hex(), send, ACTOR, BOT):
            yield
    else:
        import aiohttp
        from contracts.mys.mys_native_enrollment import FixtureResponse

        def request(session, method, url, **kwargs):
            if url.endswith("/getGameRecordCard"):
                assert method == "GET" and kwargs["params"] == {"uid": ACCOUNT}
                calls.append("roles")
                return FixtureResponse(payload)
            consent.append(consent_for_request(method, url, **kwargs))
            calls.append("exchange")
            return FixtureResponse({"retcode": 0, "data": {"uid": ACCOUNT, "cookie_token": COOKIE}})

        with patch.object(aiohttp.ClientSession, "request", request):
            yield


async def probe(loader, worker, consent):
    sys.addaudithook(offline)
    data = Path.cwd() / "data"
    if loader:
        sys.path.insert(0, str(worker))
        import sayu_compat as host
        from game_profile import PACKAGE, PREFIX
        from plugin_bindings import binding_scope
        from plugin_runtime import PluginRuntime
        from port_errors import IssuerUnavailable, Unsupported
        from service_settings import management_scope

        data.mkdir()
        host.install(PACKAGE, PREFIX, data, source_root=Path.cwd())
        runtime = PluginRuntime(data)
        runtime.install(Path.cwd(), PACKAGE)
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
        scope = binding_scope(ACTOR, BOT, True, uid_write=True, account_records=True)
    else:
        sys.path.insert(0, str(Path.cwd()))
        from gsuid_core.utils.database import base_models

        await base_models.init_database()
        from gsuid_core.utils._mihoyo_compat import ensure_legacy_mihoyo_tables
        from gsuid_core.utils.database.startup import ensure_core_database_tables

        await ensure_core_database_tables()
        await ensure_legacy_mihoyo_tables()
        scope = nullcontext()

    try:
        from gsuid_core.utils.cookie_manager import add_ck
        from gsuid_core.utils.database.models import GsBind, GsUser

        calls = []
        with scope:
            assert await GsBind.insert_uid(ACTOR, BOT, UID) == 0
            await GsUser.full_insert_data(
                user_id=ACTOR, bot_id=BOT, uid=UID, mys_id=ACCOUNT, stoken=VALID, cookie="prior-cookie",
            )
            before = snapshot()
            with publisher(loader, calls, consent):
                text, status = await add_ck.deal_ck(BOT, INPUT, ACTOR, "TEXT")
                assert status == 0 and text == (SAFE if loader else SAFE.replace("账号", f"账号{ACCOUNT}", 1))
                assert snapshot() == before
                summary = await add_ck.refresh_ck_by_uid_list(BOT, {UID: ACTOR})
                assert summary == f"执行完成~成功刷新CK0个！跳过0个!\nUID{UID}:可能是SK已过期~"
                assert snapshot() == before
                if loader:
                    picture, count = await add_ck.deal_ck(BOT, INPUT, ACTOR)
                    assert (picture, count) == await add_ck._deal_ck_to_pic(SAFE)
                    assert calls.pop() == "roles"
            assert calls == ["roles", "exchange", "roles"]
            if loader:
                for invalid in (
                    {"retcode": -100, "data": EMPTY["data"]},
                    {"data": EMPTY["data"]},
                    {**EMPTY, "code": -1},
                    {"retcode": 0, "data": {"list": [{}]}},
                    {"retcode": 0, "data": {"list": [{"game_id": 99}]}},
                ):
                    with publisher(True, [], consent, invalid):
                        try:
                            await add_ck.deal_ck(BOT, INPUT, ACTOR)
                        except Unsupported:
                            pass
                        else:
                            raise AssertionError("unconfirmed roles accepted")
                try:
                    await add_ck.deal_ck(BOT, INPUT, ACTOR)
                except IssuerUnavailable:
                    pass
                else:
                    raise AssertionError("missing issuer accepted")
                assert snapshot() == before
        return dict(status=status, calls=calls, unchanged=True, consent=consent)
    finally:
        if loader:
            await runtime.stop()
        else:
            await base_models.engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("worker", "loader-python", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--worker-sha256", required=True)
    parser.add_argument("--child", choices=("native", "loader"))
    parser.add_argument("--consent")
    args = parser.parse_args()
    if sha256(args.worker.read_bytes()).hexdigest() != args.worker_sha256:
        parser.error("worker hash mismatch")
    if args.child:
        record = asyncio.run(probe(args.child == "loader", args.worker, [args.consent] if args.consent else []))
    else:
        worker = args.worker.resolve()
        records = {}
        with tempfile.TemporaryDirectory(dir=args.output.resolve().parent) as tmp:
            for mode, python in (("native", sys.executable), ("loader", args.loader_python.resolve())):
                work = Path(tmp) / mode
                work.mkdir()
                if mode == "native":
                    manifest = copy_reference(REFERENCE, work)
                result = work / "result.json"
                env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "LANG"}}
                env.update(TEMP=str(work), TMP=str(work), TMPDIR=str(work))
                subprocess.run([
                    python, "-IB", "-X", "utf8", Path(__file__).resolve(), "--child", mode,
                    "--worker", worker, "--worker-sha256", args.worker_sha256,
                    "--loader-python", args.loader_python.resolve(), "--output", result,
                    *(["--consent", records["native"]["consent"][0]] if mode == "loader" else []),
                ], cwd=work, env=env, timeout=90, check=True)
                records[mode] = json.loads(result.read_bytes())
            record = records["loader"]
            assert record == records["native"]
            del record["consent"]
            record.update(reference=COMMIT, manifest=manifest, worker_sha256=sha256(worker.read_bytes()).hexdigest(),
                          redacted_text_and_image=True, rejected_invalid_and_missing_authority=True)
    args.output.write_text(json.dumps(record, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
