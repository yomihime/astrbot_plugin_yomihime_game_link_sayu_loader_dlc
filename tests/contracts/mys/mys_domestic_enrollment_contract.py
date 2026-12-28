"""Compare native enrollment with an isolated, signed loopback device issuer."""

import argparse
import asyncio
import base64
from contextlib import closing, contextmanager, ExitStack
import hashlib
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import runpy
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from urllib.parse import urlsplit
from unittest.mock import patch
from zipfile import ZipFile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.mys.fixture_role_ids import NOTE_PROFILE, OTHER_ROLE, PRIMARY_ROLE, SECOND_BINDING_ROLE
from contracts.media.image_contract_fixture import pixel_signature, set_image_quality
from contracts.mys.mys_cookie_application_fixture import account_device, account_cookie_application
from contracts.mys.mys_native_enrollment import read_frame, write_frame
from contracts.mys.mys_package_session_fixture import ACCOUNT
from contracts.support.reference import copy_reference, COMMIT as REFERENCE_COMMIT
from contracts.delivery import player_delivery_contract as delivery
from contracts.accounts import upstream_account_contract as upstream

TABLES = ("gsuid", "gsuser", "gscache")
EMPTY = dict.fromkeys(TABLES, 0)
CARD = "/game_record/card/wapi/getGameRecordCard"
SESSION_PATH = "/game_record/app/hkrpg/aapi/widget"
WEB_PATH = "/game_record/genshin/aapi/widget/v2"
WEB_PLUGIN = (
    Path(__file__).resolve().parents[3] / "tests/player_fixture/session_widget.py"
)
PROFILE_PLUGIN = WEB_PLUGIN.with_name("stored_device.py")
GAMES = {"genshin": ("gs", 2, "cn_gf01"), "starrail": ("sr", 6, "prod_gf_cn")}


def sha(value):
    return hashlib.sha256(value.encode("utf8")).hexdigest()


def note_path(game):
    suffix = "genshin/api/dailyNote" if game == "genshin" else "hkrpg/api/note"
    return "/game_record/app/" + suffix


def status_text(game, text):
    assert ("185/300" if game == "starrail" else "174/200") in text
    return sha(text)


def session_headers():
    from contracts.mys.mys_role_card_contract import application_constants

    headers = application_constants(False)
    del headers["Origin"]
    headers.update(
        {
            "x-rpc-channel": "beta",
            "x-rpc-device_model": "Mi 10",
            "x-rpc-sys_version": "12",
            "User-Agent": "okhttp/4.8.0",
            "Referer": "https://app.mihoyo.com",
        }
    )
    return headers


def web_headers():
    from contracts.mys.mys_role_card_contract import application_constants

    return {**application_constants(False), "x-rpc-channel": "miyousheluodi"}


def web_response(index):
    if index == 1:
        return {"retcode": 0, "data": {"current_resin": 174, "max_resin": 200}}
    return {"retcode": -100, "message": "controlled refusal"}


def session_response():
    return {
        "retcode": 0,
        "data": {
            "current_stamina": 185,
            "max_stamina": 300,
            "stamina_recover_time": 0,
            "accepted_expedition_num": 0,
            "total_expedition_num": 4,
            "expeditions": [],
            "current_train_score": 20,
            "max_train_score": 500,
            "current_rogue_score": 0,
            "max_rogue_score": 100,
            "has_signed": False,
            "sign_url": "",
            "home_url": "",
            "note_url": "",
        },
    }


def role_response(game, values, target=PRIMARY_ROLE):
    if values.get("mode") == "empty":
        return {"retcode": 0, "data": {"list": []}}
    roles = [target]
    if "main_role" in values:
        # Native intake stores the last card role as main. Its zero-based
        # insertion leaves the second element in the model's uid_1 column.
        roles = [values["first_role"], target, values["main_role"]]
    return {
        "retcode": 0,
        "data": {"list": [{"game_id": GAMES[game][1], "game_role_id": role} for role in roles]},
    }


def check_role_index(paths, game, values, target=PRIMARY_ROLE):
    prefix = GAMES[game][0]
    column = "uid" if prefix == "gs" else "sr_uid"
    region = "region" if prefix == "gs" else "sr_region"
    found = []
    for db, tables in databases(paths):
        if "gsuid" in tables:
            found.extend(db.execute(
                f"SELECT i.main_uid, i.uid_1, u.{region} FROM gsuid AS i "
                f"JOIN gsuser AS u ON u.{column}=i.main_uid WHERE i.game_name=?",
                (prefix,),
            ))
    assert found == [(values["main_role"], target, values["main_region"])]


def commands(game, kind, values):
    field = "login_ticket" if kind == "ticket" else "stoken"
    text = f"core添加 account_id={ACCOUNT};{field}={values[kind]}"
    if values.get("mid") and kind == "ticket":
        text += ";mid=" + values["mid"]
    elif values.get("mid"):
        text = f"core添加 stuid_v2={ACCOUNT};stoken_v2={values[kind]};stmid_v2={values['mid']}"
    return [
        ("bind", "A", GAMES[game][0] + "绑定UID " + PRIMARY_ROLE),
        ("cookie", "A", text),
    ]


def widget_methods(values):
    return ("typed", "mapped" if "main_role" in values else "direct")


def databases(files):
    for path in files:
        if path.suffix not in (".sqlite3", ".db"):
            continue
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            tables = {
                r[0].lower()
                for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            yield db, tables


def counts(files):
    result = EMPTY.copy()
    found = set()
    for db, tables in databases(files):
        for table in tables.intersection(TABLES):
            found.add(table)
            result[table] += db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
    assert found == set(TABLES)
    return result


async def native_handler(libraries, game, kind, values):
    observations = []
    snapshots = []
    methods = []
    unbound = []
    device_results = []
    devices = []
    messages = commands(game, kind, values)
    accepted = values.get("mode") == "accepted"
    if values.get("reopen"):
        messages = [("status", "A", GAMES[game][0] + "当前状态")]
        if values.get("clear_before_read"):
            messages.insert(0, ("profile", "A", "fixtureprofile missing"))
        if values.get("web"):
            messages += [
                (method, "A", "fixturesession" + method) for method in widget_methods(values)
            ]
        if values.get("mapped_refresh"):
            messages.append(("mapped_refresh", "A", "core刷新CK"))
    elif values.get("refresh"):
        messages = [("refresh", "A", "core刷新CK")]
        if values.get("refuse_refresh") and values.get("stored_profile"):
            messages.insert(0, ("profile", "A", "fixtureprofile " + values["stored_profile"]))
    selected = values["issued_session"] if kind == "ticket" else values["session"]

    alias = {"mid": values["mid"]} if "mid" in values else {}
    expected_session = f"stuid={ACCOUNT};stoken={selected}"
    if alias:
        expected_session += ";mid=" + alias["mid"]
    lazy_fp = values.get("read_fp")
    passport_device = []

    def publisher(method, url, headers, key, details, *, params=None, body=None):
        from gsuid_core.utils.api.mys.api import (
            DEVICE_LOGIN,
            GET_COOKIE_TOKEN,
            EXCHANGE_TOKEN,
            GET_FP,
            GET_STOKEN_BY_LOGIN_TICKET,
            MIHOYO_BBS_PLAYER_INFO,
            SAVE_DEVICE,
        )

        path = urlsplit(str(url))._replace(query="").geturl()
        if path == "https://api-takumi-record.mihoyo.com" + WEB_PATH:
            # The native hook is before aiohttp serializes the integer.
            assert (
                method == "GET"
                and params == {"game_id": 2}
                and type(params["game_id"]) is int
            )
            lower = {name.lower(): value for name, value in headers.items()}
            assert (
                lower["cookie"] == expected_session and lower["ds"]
            )
            assert all(lower[k.lower()] == v for k, v in web_headers().items())
            assert "x-rpc-device_id" not in lower and "x-rpc-device_fp" not in lower
            observations.append(["session", "GET"])
            return web_response(observations.count(["session", "GET"]))
        session_read = game == "starrail"
        resource = SESSION_PATH if session_read else note_path(game)
        if path == "https://api-takumi-record.mihoyo.com" + resource:
            lower = {name.lower(): value for name, value in headers.items()}
            assert values["reopen"] and method == "GET"
            assert lower["ds"] and lower["x-rpc-device_fp"] == (lazy_fp or values["fingerprint"])
            if session_read:
                assert not params and not urlsplit(str(url)).query
                assert lower["cookie"] == expected_session
                assert all(lower[k.lower()] == v for k, v in session_headers().items())
            else:
                assert params == {"role_id": PRIMARY_ROLE, "server": GAMES[game][2]}
                if values.get("stored_profile"):
                    assert "ExampleModel" in lower["user-agent"]
                assert (
                    lower["cookie"]
                    == f"account_id={ACCOUNT};cookie_token={values['cookie']}"
                )
            assert any(
                db.execute("SELECT device_id FROM gsuser").fetchall()
                == [(lower["x-rpc-device_id"],)]
                for db, tables in databases((Path.cwd() / "data").rglob("*"))
                if "gsuser" in tables
            )
            observations.append(["note", "accepted"])
            return (
                session_response()
                if session_read
                else upstream.mys_session.account_response(resource, game)
            )
        for category, endpoint in (
            ("device-registration", GET_FP),
            ("device-login", DEVICE_LOGIN),
            ("device-save", SAVE_DEVICE),
        ):
            if path == endpoint.get(False):
                assert method == "POST"
                if category in ("device-login", "device-save"):
                    assert headers["Cookie"] == expected_session
                    if values.get("refresh") and values.get("stored_profile"):
                        assert headers["x-rpc-device_model"] == "ExampleModel"
                        assert headers["x-rpc-device_name"] == "Fixture ExampleModel"
                        assert headers["x-rpc-device_fp"] == values["fingerprint"]
                    devices.append(
                        (headers["x-rpc-device_fp"], headers["x-rpc-device_id"])
                    )
                if accepted:
                    observations.append([category, "accepted"])
                    fp = lazy_fp if values.get("reopen") and lazy_fp else values["fingerprint"]
                    return {
                        "retcode": 0,
                        "data": {"code": 200, "device_fp": fp},
                    }
                observations.append([category, "denied"])
                return {"retcode": -1, "message": "unavailable"}
        if path == GET_STOKEN_BY_LOGIN_TICKET.get(False):
            assert method == "GET" and params == {
                "login_ticket": values["ticket"],
                "uid": ACCOUNT,
                "token_types": "3",
            }
            observations.append(["ticket", "accepted"])
            return {
                "retcode": 0,
                "data": {
                    "list": [{"name": "stoken", "token": values["issued_session"]}]
                },
            }
        if path == EXCHANGE_TOKEN.get():
            purpose = body["dst_token_type"]
            assert alias and purpose in (4, 2) and method == "POST" and not params
            assert body == dict(src_token=dict(token=selected, token_type=1), dst_token_type=purpose, **alias)
            assert "Cookie" not in headers and headers["DS"]
            device = (headers["x-rpc-device_id"], headers["x-rpc-device_fp"])
            if purpose == 2:
                assert passport_device == [device]
                observations.append(["login-token", "denied"])
                return {"retcode": -777}
            passport_device.append(device)
            if values.get("refuse_refresh"):
                observations.append(["cookie", "denied"])
                return {"retcode": -100, "message": "session rejected"}
            observations.append(["cookie", "accepted"])
            return {"retcode": 0, "data": {"token": {"token": values["cookie"]}}}
        if path == GET_COOKIE_TOKEN.get(False):
            assert method == "GET" and not alias and params == {"stoken": selected, "uid": ACCOUNT}
            assert (headers["x-rpc-device_id"], headers["x-rpc-device_fp"]) == account_device(ACCOUNT)
            assert headers["Cookie"] == expected_session
            cookies = SimpleCookie(headers["Cookie"])
            assert {k: v.value for k, v in cookies.items()} == {
                "stuid": ACCOUNT,
                "stoken": selected,
                **alias,
            }
            if values.get("refuse_refresh"):
                observations.append(["cookie", "denied"])
                return {"retcode": -100, "message": "session rejected"}
            observations.append(["cookie", "accepted"])
            return {
                "retcode": 0,
                "data": {"uid": ACCOUNT, "cookie_token": values["cookie"]},
            }
        if path == MIHOYO_BBS_PLAYER_INFO.get(False):
            assert method == "GET" and params == {"uid": ACCOUNT}
            cookies = SimpleCookie(headers["Cookie"])
            assert {k: v.value for k, v in cookies.items()} == {
                "account_id": ACCOUNT,
                "cookie_token": values["cookie"],
            }
            observations.append(["role-card", "accepted"])
            return role_response(game, values)
        return None

    original_trace = upstream.mys_session.handler_trace

    @contextmanager
    def trace(calls):
        with original_trace(calls, extra=("send_refresh_ck_msg",)):
            previous = sys.getprofile()

            def observe(frame, event, value):
                name = frame.f_code.co_name
                if (
                    event == "return"
                    and name == "ck_in_new_device"
                    and isinstance(value, tuple)
                ):
                    device_results.append(value)
                if event == "call" and name in ("_deal_ck", "ck_in_new_device"):
                    if name not in methods:
                        methods.append(name)
                if event == "return" and name == "_deal_ck" and type(value) is str:
                    if values.get("mode") == "empty":
                        assert value == f"你的米游社账号{ACCOUNT}尚未绑定游戏账号,请前往米游社操作！"
                        unbound.append(value.replace(ACCOUNT, ""))
                    methods.append(
                        "intake_success_text"
                        if "添加Cookies成功" in value
                        else "intake_other_text"
                    )
                if previous:
                    previous(frame, event, value)

            sys.setprofile(observe)
            try:
                yield
            finally:
                sys.setprofile(previous)
        snapshots.append(counts((Path.cwd() / "data").rglob("*")))

    lifecycle = {"phase": "initialize", "finished": [], "logged_errors": []}
    with ExitStack() as stack:
        set_image_quality(Path.cwd() / "data", 37)
        compact = upstream.compact

        def observe_part(kind, data):
            part = compact(kind, data)
            if kind == "image":
                part["pixels"] = pixel_signature(
                    base64.b64decode(data.removeprefix("base64://"), validate=True)
                )
            return part

        stack.enter_context(patch.object(upstream, "compact", observe_part))

        def scenarios(*a, **kw):
            if messages[0][0] == "profile":
                runpy.run_path(str(PROFILE_PLUGIN))
            if values.get("web") and values.get("reopen"):
                runpy.run_path(str(WEB_PLUGIN))
            return messages

        stack.enter_context(patch.object(upstream.mys_session, "scenarios", scenarios))
        stack.enter_context(patch.object(upstream.mys_session, "reply", publisher))
        stack.enter_context(patch.object(upstream.mys_session, "handler_trace", trace))
        result = await upstream.child(
            game, "native", Path.cwd(), libraries, stack, lifecycle, True
        )
    if values.get("reopen") and values.get("clear_before_read"):
        profile = result["cases"].pop(0)
        assert [p.get("text") for p in profile["parts"]] == ["profile stored"]
    intake = result["cases"][0 if values.get("reopen") else -1]
    assert "error" not in intake and lifecycle["scheduler_stopped"]
    if "main_role" in values:
        check_role_index((Path.cwd() / "data").rglob("*"), game, values)
    if values.get("reopen"):
        web = []
        if values.get("web"):
            web = [
                json.loads("".join(p["text"] for p in r["parts"]))
                for r in result["cases"][1:3]
            ]
            assert web == [web_response(1)["data"], -100]
        mapped_refresh = None
        if values.get("mapped_refresh"):
            case = result["cases"][-1]
            assert any(h.endswith(".send_refresh_ck_msg") for h in case["executed_handlers"])
            summary = "".join(p["text"] for p in case["parts"])
            assert "成功刷新CK0个！跳过1个!" in summary
            mapped_refresh = sha(summary)
        expected_reads = [["note", "accepted"]] + [["session", "GET"]] * len(web)
        if lazy_fp:
            expected_reads.insert(0, ["device-registration", "accepted"])
            assert any(
                db.execute("SELECT fp FROM gsuser").fetchall() == [(lazy_fp,)]
                for db, tables in databases((Path.cwd() / "data").rglob("*"))
                if "gsuser" in tables
            )
        assert observations == expected_reads
        assert any(h.endswith(".send_daily_info") for h in intake["executed_handlers"])
        return {
            "text": status_text(game, "".join(p["text"] for p in intake["parts"])),
            "web": web,
            "mapped_refresh": mapped_refresh,
            "http": observations,
        }
    if values.get("refresh"):
        if messages[0][0] == "profile":
            part, = result["cases"][0]["parts"]
            assert part["text"] == "profile stored"
            assert snapshots.pop(0) == dict(EMPTY, gsuser=1, gsuid=1)
        assert any(
            h.endswith(".send_refresh_ck_msg") for h in intake["executed_handlers"]
        )
        text = "".join(p["text"] for p in intake["parts"])
        if values.get("refuse_refresh"):
            assert "成功刷新CK0个" in text and not devices
            assert observations[-1] == ["cookie", "denied"]
            assert snapshots == [dict(EMPTY, gsuser=1, gsuid=1)]
            rows = [
                result
                for db, tables in databases((Path.cwd() / "data").rglob("*"))
                if "gsuser" in tables
                for result in db.execute(
                    "SELECT cookie=?, stoken=?, fp IS ?, device_info IS ? FROM gsuser WHERE mys_id=?",
                    (
                        f"account_id={ACCOUNT};cookie_token={values['cookie']}",
                        expected_session,
                        None if values.get("stored_profile") == "missing" else values["fingerprint"],
                        NOTE_PROFILE if values.get("stored_profile") else None,
                        ACCOUNT,
                    ),
                )
            ]
            assert rows == [(1, 1, 1, 1)]
            return {"text": sha(text), "tables": snapshots, "http": observations}
        assert "成功刷新CK1个" in text
        assert len(device_results) == 1 and devices == [device_results[0][:2]] * 2
        assert ["cookie", "accepted"] in observations
        assert ["role-card", "accepted"] in observations
        # Reuse a non-shared device fingerprint across refresh. A profile
        # explicitly missing its fingerprint must register before login.
        start = observations.index(["role-card", "accepted"]) + 1
        stages = [name for name, _ in observations[start:]]
        expected = ["device-login", "device-save"]
        if values.get("stored_profile") == "missing":
            expected.insert(0, "device-registration")
        assert stages == expected
        assert snapshots == [dict(EMPTY, gsuser=1, gsuid=2)]
        matches = []
        for db, tables in databases((Path.cwd() / "data").rglob("*")):
            if "gsuser" in tables:
                matches.extend(
                    db.execute(
                        "SELECT cookie=?, stoken=?, device_id=?, fp IS ?, device_info IS ? FROM gsuser WHERE mys_id=?",
                        (
                            f"account_id={ACCOUNT};cookie_token={values['cookie']}",
                            expected_session,
                            devices[0][1],
                            None if lazy_fp and not values.get("clear_before_read") else devices[0][0],
                            NOTE_PROFILE if values.get("stored_profile") else None,
                            ACCOUNT,
                        ),
                    )
                )
        assert matches == [(1, 1, 1, 1, 1)]
        return {"text": sha(text), "tables": snapshots, "http": observations}
    assert any(
        name.endswith(".send_add_ck_msg") for name in intake["executed_handlers"]
    )
    assert snapshots[0] == EMPTY and "_deal_ck" in methods
    assert ["role-card", "accepted"] in observations
    if values.get("mode") == "empty":
        from gsuid_core.utils.cookie_manager.add_ck import _deal_ck_to_pic

        assert snapshots == [EMPTY, EMPTY] and not (devices or device_results)
        assert "ck_in_new_device" not in methods and "intake_success_text" not in methods
        part, = intake["parts"]
        assert part["image_bytes"] > 0
        # Only the display differs. Project out the private identifier and
        # render with the original converter at the same negotiated quality.
        text, = unbound
        expected, status = await _deal_ck_to_pic(text)
        assert not status
        return dict(tables=snapshots, methods=methods, http=observations, image=pixel_signature(expected),
                    native_size=part["pixels"]["size"], status=status)
    outcome = "accepted" if accepted else "denied"
    assert ["device-registration", outcome] in observations
    images = [p["image_bytes"] for p in intake["parts"] if "image_bytes" in p]
    assert len(intake["parts"]) == len(images) == 1 and images[0] > 0
    assert "intake_success_text" in methods
    assert snapshots[1] == dict(EMPTY, gsuid=1, gsuser=1)
    assert len(device_results) == 1 and len(device_results[0]) == 4
    # Compare in memory. Receipts contain neither credentials nor device values.
    fp, device_id, _, _ = device_results[0]
    stages = ["registration", "login"] + (["save"] if accepted else [])
    assert devices == [(fp, device_id)] * (len(stages) - 1)
    assert observations[-len(stages):] == [["device-" + name, outcome] for name in stages]
    writes = []
    for db, tables in databases((Path.cwd() / "data").rglob("*")):
        if "gsuser" in tables:
            writes.extend(
                db.execute(
                    "SELECT fp IS ?, device_id IS ?, cookie = ?, stoken = ? "
                    "FROM gsuser WHERE mys_id=?",
                    (
                        fp,
                        device_id,
                        f"account_id={ACCOUNT};cookie_token={values['cookie']}",
                        expected_session,
                        ACCOUNT,
                    ),
                )
            )
    assert writes == [(1, 1, 1, 1)]
    return {
        "tables": snapshots,
        "methods": methods,
        "device_result": {
            "arity": len(device_results[0]),
            "fingerprint_is_null": fp is None,
            "device_id_present": isinstance(device_id, str) and bool(device_id),
            "stored_fields_match_result": True,
            "session_and_cookie_match_exchange": True,
        },
        "http": observations,
        "images": images,
        "image": intake["parts"][0]["pixels"],
    }


def run_native(
    args,
    work,
    binding,
    values,
    *,
    child_script=__file__,
    reopen=False,
    inherit_path=True,
):
    copy_reference(args.reference_source, work)
    lock = json.loads(
        (Path(__file__).resolve().parents[3] / "profiles/lock.json").read_bytes()
    )
    pinned = lock[args.profile]
    with Path(binding[3]).open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
        assert digest == binding[4] == pinned["snapshot_sha256"]
        source.seek(0)
        with ZipFile(source) as archive:
            archive.extractall(work / "gsuid_core/plugins")
    home = work / "private-home"
    home.mkdir()
    inherited = {"SYSTEMROOT", "WINDIR", "LANG", "PROCESSOR_ARCHITECTURE"}
    if inherit_path:
        inherited.add("PATH")
    env = {key: value for key, value in os.environ.items() if key.upper() in inherited}
    env.update(
        dict.fromkeys(
            (
                "HOME",
                "USERPROFILE",
                "APPDATA",
                "LOCALAPPDATA",
                "TEMP",
                "TMP",
                "XDG_CACHE_HOME",
            ),
            str(home),
        )
    )
    venv = Path(binding[0]).parent.parent
    libraries = (
        venv / "Lib/site-packages"
        if os.name == "nt"
        else next((venv / "lib").glob("python*/site-packages"))
    )
    argv = [
        str(args.native_python.resolve()),
        "-IB",
        "-X",
        "utf8",
        str(Path(child_script).resolve()),
        "--native-child",
        str(libraries),
        args.profile,
        args.kind,
    ]

    def invoke(payload):
        child = subprocess.run(
            argv,
            input=json.dumps(payload).encode("ascii") + b"\n",
            cwd=work,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=180,
            check=True,
        )
        return json.loads(child.stdout)

    report = invoke(values)
    if values.get("renewal") and "error" not in report:
        report["refusal"] = invoke(dict(values, refresh=True, refuse_refresh=True))
        updates = values["renewal"]
        values = dict(values, **(updates if isinstance(updates, dict) else {"cookie": updates}))
        report["refresh"] = invoke(dict(values, refresh=True))
    if reopen and "error" not in report:
        report["reopened"] = invoke(dict(values, reopen=True))
    report.update(snapshot_sha256=digest, upstream_commit=pinned["commit"])
    return report


class Domestic:
    native_reference = REFERENCE_COMMIT
    initial_login_source = "sayu_player_cn"
    overseas = False
    worker_script = str(Path(__file__).resolve())

    def __init__(self, args, root):
        self.args = args
        self.profile = root / "profile"
        self.values = {
            "ticket": secrets.token_hex(20),
            "session": secrets.token_hex(20),
            "issued_session": "ygls1_" + secrets.token_hex(32),
            "cookie": "yglc1_" + secrets.token_hex(32),
        }
        self.serialized = f"account_id={ACCOUNT};cookie_token={self.values['cookie']}"
        if args.mapped_role:
            self.values.update(
                first_role=OTHER_ROLE, main_role=SECOND_BINDING_ROLE,
                main_region=GAMES[args.profile][2],
                mapped_refresh=args.refresh,
            )
        if args.v2:
            self.values["mid"] = secrets.token_hex(10)
            key = "issued_session" if args.kind == "ticket" else "session"
            self.values[key] = "v2_" + self.values[key]
        self.calls = []
        self.wrong_session = False
        self.refreshing = False
        self.web = False
        self.web_calls = 0
        self.values["web"] = args.web
        self.values["stored_profile"] = args.stored_profile
        self.values["clear_before_read"] = args.clear_before_read
        if args.clear_before_read or (args.stored_profile == "missing" and args.profile == "starrail"):
            # The original refresh updates by the default role column. A
            # secondary-only account first persists its fingerprint on use.
            self.values["read_fp"] = secrets.token_hex(7)[:13]
        self.seeding = False
        self.seeded = False
        self.interleaved = False
        self.refuse_refresh = False
        self.metadata = dict(
            fingerprint=secrets.token_hex(7)[:13],
            device_id=str(uuid.uuid4()),
            seed_id=str(uuid.uuid4()),
            seed_time=str(time.time_ns() // 1_000_000),
        )
        self.images = {}
        self.frame_image_count = 0
        self.values.update(mode=args.mode, fingerprint=self.metadata["fingerprint"])
        set_image_quality(self.profile / "resources", 37)

    async def observe_result(self, services, context, result):
        if hasattr(result, "command_reply"):
            assert result.document is None
            if result.command_reply is not None:
                assert result.privacy.value == "private"
                self.frame_image_count += sum(
                    part.kind == "image" for frame in result.command_reply.frames for part in frame
                )
            return
        from yomihime_game_link_sdk import CacheVisibility

        if result.document is not None:
            for block in result.document.ordered_blocks:
                if block.kind == "image":
                    assert block.visibility.value == "private"
                    scope = await services.scopes.bind(context)
                    content = await scope.resources.read(
                        block.asset_id, visibility=CacheVisibility.USER
                    )
                    self.images[block.asset_id] = pixel_signature(content)

    def test_plugin(self, generation):
        if not (self.web or self.seeding):
            return generation / "source"
        plugin = "GenshinUID" if self.args.profile == "genshin" else "StarRailUID"
        target = generation / "fixture-source" / plugin
        target.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PROFILE_PLUGIN if self.seeding else WEB_PLUGIN, target / "__init__.py")
        shutil.copyfile(
            Path(__file__).with_name("fixture_role_ids.py"),
            target / "fixture_role_ids.py",
        )
        return target.parent

    def player_policy(self, owner):
        from ygl_test_subject.services.player_delivery import (
            PlayerApplicationHeaders,
            PlayerDelivery,
        )
        from contracts.mys.mys_cn_note_contract import application
        from ygl_test_subject.services.player_source import (
            PlayerReadPolicy,
            PlayerQueryField,
            PlayerRoleQuery,
            PlayerRoleResource,
        )

        region = GAMES[self.args.profile][2]
        headers = application(self.args.profile, custom=bool(self.args.stored_profile))
        role = PlayerRoleQuery("role_id", "server", (region,))
        additional = ()
        fields = ("stuid", "stoken", "mid") if self.args.v2 else ("stuid", "stoken")
        if self.args.profile == "starrail":
            additional = (
                PlayerRoleResource(
                    SESSION_PATH,
                    role,
                    session_fields=fields,
                    session_headers=PlayerApplicationHeaders(
                        tuple(session_headers().items()), issuer_device=True
                    ),
                ),
            )
        if self.args.web:
            additional = (
                PlayerRoleResource(
                    WEB_PATH,
                    PlayerRoleQuery(
                        "role_id",
                        "server",
                        (region,),
                        (PlayerQueryField("game_id", ("2",)),),
                    ),
                    session_fields=fields,
                    session_headers=PlayerApplicationHeaders(
                        tuple(web_headers().items())
                    ),
                ),
            )
        return PlayerReadPolicy(
            owner,
            "sayu_player_cn",
            "api-takumi-record.mihoyo.com",
            note_path(self.args.profile),
            "account",
            role,
            PlayerDelivery(
                CARD,
                cookie_names=("account_id", "cookie_token"),
                proof_header="DS",
                role_headers=PlayerApplicationHeaders(
                    tuple(headers.items()), issuer_device=True
                ),
                exchange_path="/private-exchange", bind_cookie_application=True,
                device_enrollment=self.args.mode != "disabled",
                stored_device_profiles=bool(self.args.stored_profile or self.args.refresh),
                initialize_stored_fingerprint="read_fp" in self.values,
            ),
            additional_roles=additional,
        )

    def external_peer(self, policy):
        from tests.fixtures.player_exchange import LiveIssuer
        from tests.fixtures.player_delivery import player_peer

        def exchange(kind, selector, claims):
            grants = {k: list(v) for k, v in claims["exchange_inputs"].items()}
            self.calls.append(kind)
            if kind.startswith("device_"):
                session = sha(self.selector)
                assert session in grants["cookie"]
                if self.seeded or self.refreshing:
                    assert claims["device_profile"] == self.profile_claim()
                    if kind == "device_initialize":
                        assert selector == self.profile_claim()["initialize_sha256"]
                    else:
                        assert selector == sha("device-profile-v1:" + session + ":" + self.profile_claim()["profile_sha256"])
                else:
                    assert selector == session
                assert claims["sub"] == ACCOUNT and claims["credential_sha256"] == sha(
                    self.serialized
                )
                if self.args.mode == "unknown" and kind == "device_login":
                    issuer.unconfirmed = True
                code = 0 if self.args.mode == "accepted" else -1
                if kind == "device_initialize":
                    assert self.calls[-2] == "device_save"
                    return code, dict(self.metadata, fingerprint=self.values["read_fp"]), grants, claims["credential_sha256"]
                return code, self.metadata, grants, claims["credential_sha256"]
            assert selector in grants[kind]
            if kind == "session":
                assert selector == sha(self.values["ticket"])
                if not self.args.v2:
                    grants["cookie"].append(sha(self.values["issued_session"]))
                return (
                    0,
                    self.values["issued_session"],
                    grants,
                    claims["credential_sha256"],
                )
            assert kind == "cookie" and selector == sha(self.selector)
            if self.args.per_input:
                assert claims["cookie_applications"][selector] == {
                    "sha256": self.cookie_application(), "device_enrollment": True,
                }
            else:
                assert claims["cookie_application_sha256"] == self.cookie_application()
            if self.refuse_refresh:
                return -100, None, grants, claims["credential_sha256"]
            return 0, self.values["cookie"], grants, sha(self.serialized)

        issuer = LiveIssuer(self.profile.parent / "issuer.sqlite", exchange)
        session_digest = sha(self.session_header)

        def sign_session(claims):
            if (
                (self.args.profile == "starrail" or self.args.web)
                and self.calls[-1] == "cookie"
                and not self.refuse_refresh
            ):
                claims["session_sha256"] = session_digest

        issuer.receipt_mutator = sign_session

        async def change_profile_before_response():
            stage = "device_initialize" if self.args.change_during_initialize else "device_save"
            if self.seeded and self.calls[-1] == stage:
                # An independent writer changes the isolated test account while
                # the worker is waiting for a confirmed external save.
                assert not self.interleaved
                with closing(sqlite3.connect(self.owner_db()[0].as_uri() + "?mode=rw", uri=True)) as db:
                    with db:
                        changed = db.execute(
                            "UPDATE gsuser SET device_info=? WHERE mys_id=? AND device_info=?",
                            (NOTE_PROFILE + "2", ACCOUNT, NOTE_PROFILE),
                        )
                        assert changed.rowcount == 1
                self.interleaved = True

        if self.args.change_profile or self.args.change_during_initialize:
            issuer.before_response = change_profile_before_response

        def material(target):
            if target["path"] in (SESSION_PATH, WEB_PATH):
                assert (
                    target["account"] == ACCOUNT
                    and target["credential_sha256"] == session_digest
                )
                expected = [["game_id", "2"]] if target["path"] == WEB_PATH else []
                assert target["query"] == expected and target["method"] == "GET"
                token = secrets.token_hex(24) if self.wrong_session else self.session
                fields = {"stuid": ACCOUNT, "stoken": token}
                if self.args.v2:
                    fields["mid"] = self.values["mid"]
                return fields, secrets.token_urlsafe(24)
            assert target["account"] == ACCOUNT and target["credential_sha256"] == sha(
                self.serialized
            )
            return {
                "account_id": ACCOUNT,
                "cookie_token": self.values["cookie"],
            }, secrets.token_urlsafe(24)

        def response(path, query):
            if path == WEB_PATH:
                assert self.web and query == {"game_id": "2"}
                self.web_calls += 1
                return web_response(self.web_calls)
            if path == SESSION_PATH:
                assert self.args.mode == "accepted" and not query
                return session_response()
            if path == note_path(self.args.profile):
                assert self.args.mode == "accepted" and self.args.profile == "genshin"
                assert query == {
                    "role_id": PRIMARY_ROLE,
                    "server": GAMES[self.args.profile][2],
                }
                return upstream.mys_session.account_response(path, self.args.profile)
            assert path == CARD and query == {"uid": ACCOUNT}
            return role_response(self.args.profile, self.values)

        return player_peer(policy, reply=response, material=material, configure_app=issuer.configure)

    def cookie_application(self):
        if not self.args.v2:
            return account_cookie_application(ACCOUNT)
        from contracts.mys.mys_passport_contract import URL

        return sha(json.dumps([
            "passport-cn-v1", "POST", URL, "2.102.1", sha(self.session),
            self.values["mid"], [4, 2],
        ], separators=(",", ":")))

    def confirm(self, peer, session):
        self.peer = peer

        def device(account):
            assert account == ACCOUNT
            if self.args.mode != "accepted":
                return None
            return {
                "id": self.metadata["device_id"],
                "fp": self.current_fp,
            }

        peer.device_for_account = device
        code = peer.confirm(
            session,
            ACCOUNT,
            secrets.token_bytes(32),
            # Session requests contain no role query. Their grant follows
            # the stored session holder, while a role GET names its target.
            role=(self.values.get("main_role", PRIMARY_ROLE)
                  if self.args.profile == "starrail" or self.web else PRIMARY_ROLE),
            region=GAMES[self.args.profile][2],
        )
        peer.codes[code][1]["exchange_inputs"] = {
            "session": [sha(self.values["ticket"])],
            "cookie": [
                sha(self.selector if self.refreshing or self.args.v2 else self.values["session"])
            ],
        }
        claims = peer.codes[code][1]
        application = self.cookie_application()
        if self.args.per_input:
            from contracts.mys.mys_game_cookie_contract import authorized_input, game_application

            (session_input,) = claims["exchange_inputs"]["cookie"]
            other = authorized_input("independent")
            claims["exchange_inputs"]["cookie"].append(other)
            claims["cookie_applications"] = {
                session_input: dict(sha256=application, device_enrollment=True),
                other: dict(sha256=game_application(), device_enrollment=False),
            }
        else:
            claims["cookie_application_sha256"] = application
        if self.seeded or self.refreshing:
            peer.codes[code][1]["device_profile"] = self.profile_claim()
        if self.web and self.args.mapped_role:
            peer.codes[code][1]["session_sha256"] = sha(self.session_header)
        return code

    def profile_claim(self):
        fp = None if self.args.stored_profile == "missing" else self.values["fingerprint"]
        info = NOTE_PROFILE if self.args.stored_profile else "OnePlus/PHK110/OP2020L1"
        profile = json.dumps([info, fp], ensure_ascii=True, separators=(",", ":"))
        claims = {
            "session_sha256": sha(self.selector),
            "profile_sha256": sha(profile),
            "fingerprint_sha256": sha(fp) if fp else None,
        }
        if "read_fp" in self.values:
            profile_input = sha("device-profile-v1:" + sha(self.selector) + ":" + sha(profile))
            claims["initialize_sha256"] = sha(json.dumps(
                ["device-initialize-v1", profile_input, PRIMARY_ROLE,
                 GAMES[self.args.profile][2], self.metadata["device_id"]],
                separators=(",", ":"),
            ))
        return claims

    @property
    def current_fp(self):
        if "device_initialize" in self.calls:
            return self.values["read_fp"]
        return self.metadata["fingerprint"]

    @property
    def session(self):
        return self.values[
            "issued_session" if self.args.kind == "ticket" else "session"
        ]

    @property
    def session_header(self):
        header = f"stuid={ACCOUNT};stoken={self.session}"
        if self.args.v2:
            return header + ";mid=" + self.values["mid"]
        return header

    @property
    def selector(self):
        return self.session_header if self.args.v2 else self.session

    def owner_db(self):
        state = sys.modules["sayu_player_fixture_state"]
        (identity,) = [v for k, v in state.identities.items() if k.endswith(":alice")]
        who, adapter = identity["actor_id"], identity["adapter_id"]
        db_path = (
            self.profile
            / "orm"
            / (sha(json.dumps([adapter, who], ensure_ascii=True)) + ".sqlite3")
        )
        return db_path, who, adapter

    def verify_owner(self, *, pending=False, previous=None, absent_fp=False):
        db, who, adapter = self.owner_db()
        device_id, cookie = previous or (self.metadata["device_id"], self.serialized)
        role = "uid" if self.args.profile == "genshin" else "sr_uid"
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            rows = conn.execute(
                f"SELECT user_id=?, bot_id=?, {role}=?, mys_id=?, fp IS ?, device_id=?, cookie=?, stoken=?, device_info IS ? FROM gsuser",
                (
                    who,
                    adapter,
                    self.values.get("main_role", PRIMARY_ROLE),
                    ACCOUNT,
                    None if absent_fp or (pending and self.args.stored_profile == "missing") else self.current_fp,
                    device_id,
                    cookie,
                    self.session_header,
                    NOTE_PROFILE + "2" if self.interleaved else NOTE_PROFILE if self.seeded else None,
                ),
            ).fetchall()
        assert rows == [(1,) * 9]
        if self.args.mapped_role:
            check_role_index([db], self.args.profile, self.values)

    async def check_restart(self, command, enable, login, binding, digest):
        from contracts.mys.mys_multi_exchange_contract import result_text

        async def set_profile(value):
            await enable(False)
            self.seeding = True
            await enable(True)
            result = await command("fixtureprofile " + value)
            assert result.status.value == "success"
            assert delivery.private_text(result) == "profile stored"
            await enable(False)
            self.seeding = False
            self.seeded = True
            await enable(True)

        snapshots = []
        steps = []
        for label, _, text in commands(self.args.profile, self.args.kind, self.values):
            if label == "cookie" and self.args.v2:
                changed = dict(self.values, mid="other-" + self.values["mid"])
                other = commands(self.args.profile, self.args.kind, changed)[1][2]
                assert (await command(other)).status.value == "error"
                # A ticket is redeemed before the handler reads the alias.
                # The next command must use that receipt exactly once.
                assert self.calls == (["session"] if self.args.kind == "ticket" else [])
                assert counts((self.profile / "orm").glob("*.sqlite3")) == EMPTY
            result = await command(text)
            steps.append(
                {
                    "step": label,
                    "status": result.status.value,
                    "error": getattr(getattr(result, "error", None), "code", None),
                }
            )
            snapshots.append(counts((self.profile / "orm").glob("*.sqlite3")))
        wire = [
            [r[0], r[1]] for r in self.peer.receipts if r[0] in ("material", "resource")
        ]
        assert wire == [["material", CARD], ["resource", CARD]]
        expected = ["session", "cookie"] if self.args.kind == "ticket" else ["cookie"]
        if self.args.mode not in ("disabled", "empty"):
            expected.extend(["device_register", "device_login"])
        if self.args.mode == "accepted":
            expected.append("device_save")
        assert steps[0]["status"] == "success"
        assert self.calls == expected, (steps, self.calls)
        if self.args.mode in ("unknown", "disabled"):
            assert steps[1]["status"] == "error" and not self.images and not self.frame_image_count
            assert snapshots == [EMPTY, dict(EMPTY, gsuid=1)]
            await enable(False)
            await enable(True)
            assert (await command(text)).status.value == "error"
            assert self.calls == expected
            # A second, manual command runs the native single-role branch
            # again. It appends the alias before calling the device service.
            repeated = counts((self.profile / "orm").glob("*.sqlite3"))
            assert repeated == dict(EMPTY, gsuid=2), repeated
            return dict(
                package=digest,
                worker=binding[2],
                mode=self.args.mode,
                exchange=self.calls,
                steps=steps,
                tables=snapshots,
                after_retry=repeated,
                device_not_resubmitted=True,
            )
        assert steps[1]["status"] == "success", steps
        if hasattr(result, "command_reply"):
            from contracts.mys.mys_reference_contract import private_frame_image

            image = pixel_signature(private_frame_image(result))
        else:
            (block,) = result.document.ordered_blocks
            image = self.images[block.asset_id]
        if self.args.mode == "empty":
            native_home = self.profile.parent / "native"
            native_home.mkdir()
            original = await asyncio.to_thread(
                run_native, self.args, native_home, binding, dict(self.values), inherit_path=False,
            )
            assert snapshots == original["tables"] == [EMPTY, EMPTY]
            assert image == original["image"] and image["size"] == original["native_size"]
            assert not original["status"]
            assert [name for name, _ in original["http"] if name in ("cookie", "role-card")] == [
                "cookie", "role-card"
            ]
            await enable(False)
            await enable(True)
            assert counts((self.profile / "orm").glob("*.sqlite3")) == EMPTY
            return dict(package=digest, worker=binding[2], mode="empty", exchange=self.calls, steps=steps,
                        tables=snapshots, native=original, image=image, redacted=True, unchanged_on_reopen=True)
        self.verify_owner()
        await enable(False)
        await enable(True)
        self.verify_owner()
        accepted = self.args.mode == "accepted"
        native_inputs = dict(self.values)
        refresh = None
        refusal = None
        if self.args.refresh and not self.args.mapped_role:
            # New issuer authority permits one new exchange. The handler gets
            # no token input and must resolve the session from the owner DB.
            assert (await command("fixture-revoke sayu_player_cn")).status.value == "success"
            if self.args.stored_profile:
                await set_profile(self.args.stored_profile)
                self.verify_owner(pending=True)
            self.refreshing = True
            self.refuse_refresh = True
            await login(self.initial_login_source)
            before = len(self.peer.receipts)
            reply = await command("core刷新CK")
            expected.append("cookie")
            assert reply.status.value == "success" and self.calls == expected
            summary = result_text(reply)
            assert "成功刷新CK0个" in summary and len(self.peer.receipts) == before
            self.verify_owner(pending=True)
            refusal = dict(
                text=sha(summary),
                tables=[counts((self.profile / "orm").glob("*.sqlite3"))],
            )
            assert (await command("fixture-revoke sayu_player_cn")).status.value == "success"
            self.refuse_refresh = False
            previous = (self.metadata["device_id"], self.serialized)
            native_inputs["renewal"] = self.values["cookie"] = (
                "yglc1_" + secrets.token_hex(32)
            )
            self.serialized = (
                f"account_id={ACCOUNT};cookie_token={self.values['cookie']}"
            )
            self.metadata.update(
                seed_id=str(uuid.uuid4()),
                seed_time=str(time.time_ns() // 1_000_000),
            )
            await login(self.initial_login_source)
            before = len(self.peer.receipts)
            reply = await command("core刷新CK")
            expected.append("cookie")
            if self.args.stored_profile == "missing":
                expected.append("device_register")
            expected.extend(["device_login", "device_save"])
            if self.args.change_profile:
                assert self.interleaved and reply.status.value == "error"
                assert self.calls == expected
                self.verify_owner(previous=previous)
                await enable(False)
                await enable(True)
                self.verify_owner(previous=previous)
                tables = counts([self.owner_db()[0]])
                assert tables == dict(gsuid=2, gsuser=1, gscache=0)
                return dict(
                    package=digest, worker=binding[2], upstream=binding[4],
                    profile=self.args.profile, stored_profile=self.args.stored_profile,
                    profile_changed_before_response=True, old_credentials_retained=True,
                    new_profile_preserved_after_restart=True, tables=tables,
                    exchange=self.calls, native_comparison=False,
                )
            assert reply.status.value == "success" and self.calls == expected, (
                reply.status.value,
                getattr(reply.error, "code", None),
                self.calls,
            )
            summary = result_text(reply)
            assert "成功刷新CK1个" in summary
            assert [[r[0], r[1]] for r in self.peer.receipts[before:]] == wire
            pending = "read_fp" in self.values and not self.args.clear_before_read
            self.verify_owner(pending=pending)
            await enable(False)
            await enable(True)
            self.verify_owner(pending=pending)
            refresh = dict(
                text=sha(summary),
                tables=[counts((self.profile / "orm").glob("*.sqlite3"))],
            )
        if self.args.clear_before_read:
            await set_profile("missing")
            self.verify_owner(pending=True)
        before = len(self.peer.receipts)
        query = GAMES[self.args.profile][0] + "当前状态"
        if accepted and self.args.profile == "starrail":
            self.wrong_session = True
            assert (await command(query)).status.value == "error"
            if "read_fp" in self.values:
                expected.append("device_initialize")
                assert self.calls == expected
                self.verify_owner()
                await enable(False)
                await enable(True)
                self.verify_owner()
            assert [r[0] for r in self.peer.receipts[before:]] == ["material"]
            self.wrong_session = False
            before = len(self.peer.receipts)
        note = await command(query)
        if self.args.clear_before_read:
            expected.append("device_initialize")
            assert self.calls == expected
            if self.args.change_during_initialize:
                assert self.interleaved and note.status.value == "error"
                assert len(self.peer.receipts) == before
                await enable(False)
                await enable(True)
                self.verify_owner(absent_fp=True)
                return dict(
                    package=digest, worker=binding[2], upstream=binding[4],
                    stale_initialization_rejected=True, resource_reads=0,
                    new_profile_preserved_after_restart=True, exchange=self.calls,
                    native_comparison=False,
                )
            self.verify_owner()
            await enable(False)
            await enable(True)
            self.verify_owner()
        calls = [r[0] for r in self.peer.receipts[before:]]
        resource = (
            SESSION_PATH
            if self.args.profile == "starrail"
            else note_path(self.args.profile)
        )
        assert all(r[1] == resource for r in self.peer.receipts[before:])
        if accepted:
            assert note.status.value == "success" and calls == [
                "material",
                "resource",
            ], (note.status.value, calls)
            note_hash = status_text(
                self.args.profile,
                result_text(note),
            )
        else:
            assert note.status.value == "error" and calls == ["material"], (
                note.status.value,
                calls,
            )
            note_hash = None
        web = []
        if self.args.web:
            await enable(False)
            self.web = True
            await enable(True)
            if self.args.mapped_role:
                before = len(self.peer.receipts)
                for method in widget_methods(self.values):
                    assert (await command("fixturesession" + method)).status.value == "error"
                assert len(self.peer.receipts) == before
                assert (await command("fixture-revoke sayu_player_cn")).status.value == "success"
                await login(self.initial_login_source)
            for method in widget_methods(self.values):
                before = len(self.peer.receipts)
                response = await command("fixturesession" + method)
                observed = [r[0] for r in self.peer.receipts[before:]]
                assert response.status.value == "success" and observed == [
                    "material",
                    "resource",
                ], (
                    method,
                    response.status.value,
                    getattr(response.error, "code", None),
                    observed,
                )
                web.append(json.loads(result_text(response, separator="")))
            assert self.web_calls == 2
            await enable(False)
            self.web = False
            await enable(True)
        mapped_refresh = None
        if self.values.get("mapped_refresh"):
            before = len(self.peer.receipts)
            response = await command("core刷新CK")
            assert response.status.value == "success" and len(self.peer.receipts) == before
            mapped_refresh = sha(result_text(response))
            self.verify_owner()
        before = len(self.peer.receipts)
        # Exercise authorization with a bound role. Unbound users would exit
        # the native handler at the UID hint, before requesting a credential.
        bind = commands(self.args.profile, self.args.kind, self.values)[0][2]
        assert (await command(bind, "bob")).status.value == "success"
        assert (await command(text, "bob")).status.value == "error"
        assert (await command("fixture-revoke sayu_player_cn")).status.value == "success"
        assert (await command(text)).status.value == "error"
        assert (await command(query)).status.value == "error"
        assert len(self.peer.receipts) == before
        self.verify_owner()
        assert self.calls == expected
        final = refresh["tables"][-1] if refresh else snapshots[-1]
        assert counts((self.profile / "orm").glob("*.sqlite3")) == final
        native_home = self.profile.parent / "native"
        native_home.mkdir()
        original = await asyncio.to_thread(
            run_native,
            self.args,
            native_home,
            binding,
            native_inputs,
            inherit_path=False,
            reopen=accepted,
        )
        if accepted:
            assert original["reopened"]["text"] == note_hash
            assert original["reopened"]["web"] == web
            assert original["reopened"]["mapped_refresh"] == mapped_refresh
        if refresh:
            assert all(
                original["refresh"][key] == value for key, value in refresh.items()
            )
            assert all(
                original["refusal"][key] == value for key, value in refusal.items()
            )
        phases = [original] + ([original["refusal"], original["refresh"]] if refresh else [])
        assert self.calls.count("cookie") == len(phases)
        for phase in phases:
            events = [name for name, _ in phase["http"] if name in ("preparation", "cookie")]
            assert events == ["cookie"]
        native_success = "intake_success_text" in original["methods"]
        loader_success = steps[-1]["status"] == "success"
        assert native_success and loader_success and snapshots == original["tables"]
        assert image == original["image"], (image["size"], original["image"]["size"])
        return {
            "package": digest,
            "worker": binding[2],
            "upstream": binding[4],
            "reference": REFERENCE_COMMIT,
            "profile": self.args.profile,
            "kind": self.args.kind,
            "mode": self.args.mode,
            "stored_profile": self.args.stored_profile,
            "clear_before_read": self.args.clear_before_read,
            "mapped_role": self.args.mapped_role,
            "mapped_refresh_skipped_without_exchange": mapped_refresh is not None,
            "wrong_widget_grant_blocked": self.args.mapped_role and self.args.web,
            "status_after_restart": note_hash,
            "session_methods": web,
            "owner_refresh": refresh,
            "owner_refresh_refusal": refusal,
            "status_calls": calls,
            "status_resource": resource,
            "wrong_session_rejected": accepted and self.args.profile == "starrail",
            "same_input": True,
            "changed_alias_blocked_before_exchange": self.args.v2 and self.args.kind == "session",
            "changed_alias_blocked_before_cookie": self.args.v2,
            "intake_output_and_storage_match": True,
            "compared_device_stages": ["register", "login"] + (["save"] if accepted else []),
            "per_input": self.args.per_input,
            "pre_cookie_events": [],
            "not_compared": ["random device bytes and production issuer"],
            "native": original,
            "loader": {
                "steps": steps,
                "http": wire,
                "exchange": self.calls,
                "tables": snapshots,
                "image": image,
                "owner_fields_after_restart": True,
                "reject_other_and_revoked": True,
            },
        }


def main():
    if sys.argv[1:2] == ["--worker-child"]:
        return delivery.offline_worker(*sys.argv[2:])
    if sys.argv[1:2] == ["--native-child"]:
        with os.fdopen(os.dup(1), "wb") as wire, open(os.devnull, "wb") as quiet:
            os.dup2(quiet.fileno(), 1)
            os.dup2(quiet.fileno(), 2)
            report = asyncio.run(
                native_handler(
                    Path(sys.argv[2]),
                    sys.argv[3],
                    sys.argv[4],
                    read_frame(sys.stdin.buffer),
                )
            )
            write_frame(wire, report)
        return
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (
        "core",
        "package",
        "native",
        "reference-source",
        "native-python",
        "output",
    ):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--core-commit", required=True)
    delivery.add_core_archive_options(parser)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=tuple(GAMES), required=True)
    parser.add_argument("--kind", choices=("ticket", "session"), required=True)
    parser.add_argument(
        "--mode",
        choices=("accepted", "denied", "disabled", "unknown", "empty"),
        default="denied",
    )
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--web", action="store_true")
    parser.add_argument("--v2", action="store_true", help="Use an alias-bound v2 session.")
    parser.add_argument("--per-input", action="store_true",
                        help="Use distinct application and device permissions on one grant.")
    parser.add_argument("--mapped-role", action="store_true",
                        help="Compare the role and session read paths for a secondary binding.")
    parser.add_argument("--stored-profile", choices=("existing", "missing"),
                        help="Set owner profile before refresh, with a stored or absent fingerprint.")
    parser.add_argument("--change-profile", action="store_true",
                        help="Loader only. Change the test row while a save is in flight.")
    parser.add_argument("--clear-before-read", action="store_true",
                        help="Clear the refreshed profile fingerprint before the first record read.")
    parser.add_argument("--change-during-initialize", action="store_true",
                        help="Loader only. Replace the profile before the initialization reply.")
    args = parser.parse_args()
    if args.mode == "empty" and args.mapped_role:
        parser.error("the empty role list has no secondary binding")
    if args.per_input and (not args.v2 or args.stored_profile or args.mode == "disabled"):
        parser.error("mixed device consent requires preapproved v2 inputs and no stored profile")
    if args.clear_before_read and (args.profile != "genshin" or args.stored_profile != "missing"):
        parser.error("clearing before a role read requires Genshin and a missing initial fingerprint")
    if args.change_during_initialize and not args.clear_before_read:
        parser.error("initialization race requires --clear-before-read")
    if args.change_profile and args.stored_profile != "existing":
        parser.error("interleaving requires an existing fingerprint")
    if args.stored_profile and not args.refresh:
        parser.error("stored profiles require refresh")
    if args.mapped_role and args.stored_profile:
        parser.error("stored device refresh needs a directly bound account row")
    if args.web and (args.mode != "accepted" or args.profile != "genshin"):
        parser.error("web session probe requires a confirmed Genshin enrollment")
    if args.refresh and args.mode != "accepted":
        parser.error("a confirmed first enrollment is required for refresh")
    from contracts.support.reference import verified_cases

    verified_cases(args.native.read_bytes(), args.profile)
    args.core = args.core.resolve()
    args.source = "sayu_player_cn"
    head = subprocess.check_output(
        ["git", "-C", str(args.core), "rev-parse", "HEAD"], text=True
    ).strip()
    assert head == args.core_commit
    subprocess.run(["git", "-C", str(args.core), "diff", "--quiet", "HEAD"], check=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        report = asyncio.run(delivery.check(args, root, Domestic(args, root)))
    report["core"] = head
    report["core_archive_sha256"] = args.core_archive_sha256
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8"
    )


if __name__ == "__main__":
    main()
