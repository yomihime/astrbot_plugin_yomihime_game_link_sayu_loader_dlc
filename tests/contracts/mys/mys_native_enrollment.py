"""Run native chat handlers in an empty offline process against the parent test issuer."""

import asyncio
from contextlib import asynccontextmanager, closing, contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit
from zipfile import ZipFile

from contracts.support.runtime_fixture import private_env, profile_libraries
from contracts.cli import case_command
from contracts.mys.mys_package_session_fixture import ACCOUNT, UID
from contracts.accounts import upstream_account_contract as upstream


def read_frame(stream):
    line = stream.readline(65536)
    if not line.endswith(b"\n"):
        raise ValueError("incomplete native enrollment observation")
    return json.loads(line)


def write_frame(stream, value):
    stream.write(json.dumps(value, ensure_ascii=True).encode("ascii") + b"\n")
    stream.flush()


@contextmanager
def private_wire():
    """Reserve the child's original stdout for frames and silence library output."""
    with os.fdopen(os.dup(1), "wb") as wire, open(os.devnull, "wb") as quiet:
        os.dup2(quiet.fileno(), 1)
        os.dup2(quiet.fileno(), 2)
        yield wire


def run_native_handler(handler, *, report_error=False):
    with private_wire() as wire:
        try:
            report = asyncio.run(handler(
                Path(sys.argv[2]), sys.argv[3], sys.argv[4], read_frame(sys.stdin.buffer),
            ))
        except Exception as exc:
            if not report_error:
                raise
            import traceback

            frames = traceback.extract_tb(exc.__traceback__)[-4:]
            report = {"error": type(exc).__name__, "stage": [[s.name, s.lineno] for s in frames]}
        write_frame(wire, report)


class FixtureResponse:
    def __init__(self, payload):
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def json(self):
        return self.payload


def enrolled_rows(work, game):
    column = "uid" if game == "genshin" else "sr_uid"
    rows = []
    for path in (work / "data").rglob("*"):
        if path.suffix not in (".db", ".sqlite3"):
            continue
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE lower(name)='gsuser'"
            ).fetchone():
                rows.extend(
                    db.execute(
                        f"SELECT user_id,bot_id,{column},mys_id,cookie,stoken FROM gsuser"
                    )
                )
    return rows


async def child(game, libraries, config, wire):
    import aiohttp

    work = Path.cwd()
    prefix = {"genshin": "gs", "starrail": "sr"}[game]
    field = {"ticket": "login_ticket", "session": "stoken"}[config["kind"]]
    commands = [
        ("bind", "A", prefix + "绑定UID " + UID),
        ("cookie", "A", f"core添加 account_id={ACCOUNT};{field}={config['input']}"),
        ("status", "A", prefix + "当前状态"),
    ]
    backend = upstream.native

    @asynccontextmanager
    async def connected(*args):
        async with backend(*args) as (send, handlers):
            from gsuid_core.utils.api.mys.api import (
                DAILY_NOTE,
                GET_ALL_TOKEN_BY_STOKEN,
                GET_STOKEN_BY_LOGIN_TICKET,
                MIHOYO_BBS_PLAYER_INFO,
            )

            allowed = {
                endpoint.get(True)
                for endpoint in (
                    GET_STOKEN_BY_LOGIN_TICKET,
                    GET_ALL_TOKEN_BY_STOKEN,
                    MIHOYO_BBS_PLAYER_INFO,
                    DAILY_NOTE,
                )
            }
            parsed = urlsplit(DAILY_NOTE.get(True))
            allowed.add(f"https://{parsed.netloc}/game_record/hkrpg/api/note")
            fallback = aiohttp.ClientSession._request

            async def transport(session, method, url, **options):
                # The offline harness handles all unrelated startup/resource requests.
                target = urlsplit(str(url))
                if target._replace(query="").geturl() not in allowed:
                    return await fallback(session, method, url, **options)
                headers = {k.lower(): v for k, v in options["headers"].items()}
                params = dict(parse_qsl(target.query))
                params.update(options.get("params") or {})
                write_frame(
                    wire,
                    {
                        "request": {
                            "method": method,
                            "host": target.hostname,
                            "path": target.path,
                            "params": params,
                            "json": options.get("json"),
                            "proof_present": bool(headers.get("ds")),
                            "headers": {
                                k: headers[k]
                                for k in (
                                    "cookie",
                                    "x-rpc-device_id",
                                    "x-rpc-device_fp",
                                )
                                if k in headers
                            },
                        }
                    },
                )
                return FixtureResponse(read_frame(sys.stdin.buffer))

            assert not enrolled_rows(work, game)
            with patch.object(aiohttp.ClientSession, "_request", transport):
                yield send, handlers

    lifecycle = {"phase": "initialize", "finished": [], "logged_errors": []}
    with (
        ExitStack() as stack,
        patch.object(upstream, "native", connected),
        patch.object(upstream.mys_session, "scenarios", lambda *a, **kw: commands),
    ):
        observed = await upstream.child(
            game, "native", work, libraries, stack, lifecycle, True
        )
    bind, enroll, status = observed["cases"]
    assert all("error" not in case for case in (bind, enroll, status))
    calls = [
        name for case in (bind, enroll, status) for name in case["executed_handlers"]
    ]
    for suffix in ("send_link_uid_msg", "send_add_ck_msg", "send_daily_info"):
        assert any(name.endswith("." + suffix) for name in calls), suffix
    (row,) = enrolled_rows(work, game)
    assert row[:4] == ("A", "onebot", UID, ACCOUNT)
    for value, key in zip(row[4:], ("cookie_digest", "session_digest"), strict=True):
        assert hashlib.sha256(value.encode()).hexdigest() == config[key], key
    daily = (
        "".join(p.get("text", "") for p in status["parts"]).replace("\n", "").strip()
    )
    assert daily and enroll["parts"]
    return {
        "daily_text": daily,
        "owner_rows": 1,
        "other_rows": 0,
        "handlers": calls,
        "intake_segments": [next(iter(p)) for p in enroll["parts"]],
        "credential_fields_match": True,
        "scheduler_stopped": lifecycle["scheduler_stopped"],
    }


async def run_native(scenario, reference_python, reference_root, binding):
    """Exchange bounded observations over pipes. Native code has no socket access."""
    from contracts.support.native_contract import copy_reference, REFERENCE_COMMIT

    source = Path(binding[3])
    with source.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == binding[4]
    libraries = profile_libraries(binding[0])
    with tempfile.TemporaryDirectory(dir=scenario.profile.parent) as temp:
        work = Path(temp).resolve()
        await asyncio.to_thread(copy_reference, Path(reference_root), work)
        with ZipFile(source) as archive:
            archive.extractall(work / "gsuid_core/plugins")
        home = work / "private-home"
        home.mkdir()
        env = private_env(home, inherit=("PATH", "PROCESSOR_ARCHITECTURE"))
        with subprocess.Popen(
            [
                str(reference_python),
                *case_command("mys", "_enrollment"),
                scenario.game,
                str(libraries),
            ],
            cwd=work,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as process:
            try:
                config = {
                    "kind": scenario.input_kind,
                    "input": scenario.ticket
                    if scenario.input_kind == "ticket"
                    else scenario.session_input,
                    "cookie_digest": hashlib.sha256(
                        scenario.serialized.encode()
                    ).hexdigest(),
                    "session_digest": hashlib.sha256(
                        f"stuid={ACCOUNT};stoken={scenario.stored_session}".encode()
                    ).hexdigest(),
                }
                write_frame(process.stdin, config)
                async with asyncio.timeout(180):
                    while True:
                        message = await asyncio.to_thread(read_frame, process.stdout)
                        if set(message) == {"report"}:
                            report = message["report"]
                            break
                        if set(message) != {"request"}:
                            raise RuntimeError(
                                "native enrollment failed at "
                                + str(message.get("stage"))
                            )
                        payload = await scenario.native_wire(message["request"])
                        write_frame(process.stdin, payload)
                    assert await asyncio.to_thread(process.wait) == 0
            finally:
                if process.poll() is None:
                    process.kill()
                    await asyncio.to_thread(process.wait)
    return {
        **report,
        "native_snapshot": binding[4],
        "native_reference": REFERENCE_COMMIT,
    }


def run_case(parser):
    import traceback

    parser.add_argument("game")
    parser.add_argument("libraries", type=Path)
    args = parser.parse_args()
    with private_wire() as wire:
        try:
            result = asyncio.run(
                child(
                    args.game, args.libraries, read_frame(sys.stdin.buffer), wire
                )
            )
        except Exception as error:
            tail = traceback.extract_tb(error.__traceback__)[-1]
            write_frame(
                wire, {"stage": f"{type(error).__name__} at {tail.name}:{tail.lineno}"}
            )
            raise SystemExit(1)
        write_frame(wire, {"report": result})
