"""Compare domestic intake under an unavailable device service using inert accounts.

Both processes use the same ephemeral credentials and role response. The native
adapter drops device requests at its HTTP boundary. The SDK talks only to its
own local TLS issuer. Neither side receives device material from the fixture.
"""

import argparse
import asyncio
from contextlib import closing, contextmanager, ExitStack
import hashlib
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixture_role_ids import PRIMARY_ROLE
from mys_native_enrollment import read_frame, write_frame
from mys_package_session_fixture import ACCOUNT
from native_contract import copy_reference, REFERENCE_COMMIT
import player_delivery_contract as delivery
import upstream_account_contract as upstream

TABLES = ("gsuid", "gsuser", "gscache")
EMPTY = dict.fromkeys(TABLES, 0)
CARD = "/game_record/card/wapi/getGameRecordCard"
GAMES = {"genshin": ("gs", 2, "cn_gf01"), "starrail": ("sr", 6, "prod_gf_cn")}


def sha(value):
    return hashlib.sha256(value.encode("utf8")).hexdigest()


def role_response(game):
    return {
        "retcode": 0,
        "data": {"list": [{"game_id": GAMES[game][1], "game_role_id": PRIMARY_ROLE}]},
    }


def commands(game, kind, values):
    field = "login_ticket" if kind == "ticket" else "stoken"
    text = f"core添加 account_id={ACCOUNT};{field}={values[kind]}"
    return [
        ("bind", "A", GAMES[game][0] + "绑定UID " + PRIMARY_ROLE),
        ("cookie", "A", text),
    ]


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
    device_results = []
    messages = commands(game, kind, values)
    selected = values["issued_session"] if kind == "ticket" else values["session"]

    def publisher(method, url, headers, key, details, *, params=None, body=None):
        from gsuid_core.utils.api.mys.api import (
            DEVICE_LOGIN,
            GET_COOKIE_TOKEN,
            GET_FP,
            GET_STOKEN_BY_LOGIN_TICKET,
            MIHOYO_BBS_PLAYER_INFO,
            SAVE_DEVICE,
        )

        path = urlsplit(str(url))._replace(query="").geturl()
        for category, endpoint in (
            ("device-registration", GET_FP),
            ("device-login", DEVICE_LOGIN),
            ("device-save", SAVE_DEVICE),
        ):
            if path == endpoint.get(False):
                assert method == "POST"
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
        if path == GET_COOKIE_TOKEN.get(False):
            assert method == "GET" and params == {"stoken": selected, "uid": ACCOUNT}
            cookies = SimpleCookie(headers["Cookie"])
            assert {k: v.value for k, v in cookies.items()} == {
                "stuid": ACCOUNT,
                "stoken": selected,
            }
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
            return role_response(game)
        return None

    original_trace = upstream.mys_session.handler_trace

    @contextmanager
    def trace(calls):
        with original_trace(calls):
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
        stack.enter_context(
            patch.object(upstream.mys_session, "scenarios", lambda *a, **kw: messages)
        )
        stack.enter_context(patch.object(upstream.mys_session, "reply", publisher))
        stack.enter_context(patch.object(upstream.mys_session, "handler_trace", trace))
        result = await upstream.child(
            game, "native", Path.cwd(), libraries, stack, lifecycle, True
        )
    intake = result["cases"][-1]
    assert "error" not in intake and lifecycle["scheduler_stopped"]
    assert any(
        name.endswith(".send_add_ck_msg") for name in intake["executed_handlers"]
    )
    assert snapshots[0] == EMPTY and "_deal_ck" in methods
    assert ["role-card", "accepted"] in observations
    assert ["device-registration", "denied"] in observations
    images = [p["image_bytes"] for p in intake["parts"] if "image_bytes" in p]
    assert len(intake["parts"]) == len(images) == 1 and images[0] > 0
    assert "intake_success_text" in methods
    assert snapshots[1] == dict(EMPTY, gsuid=1, gsuser=1)
    assert len(device_results) == 1 and len(device_results[0]) == 4
    # Compare in memory. Receipts contain neither credentials nor device values.
    fp, device_id, _, _ = device_results[0]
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
                        f"stuid={ACCOUNT};stoken={selected}",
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
    }


def run_native(args, work, binding, values, *, child_script=__file__, reopen=False, inherit_path=True):
    copy_reference(args.reference_source, work)
    lock = json.loads(
        (Path(__file__).resolve().parents[1] / "profiles/lock.json").read_bytes()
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
    if reopen and "error" not in report:
        report["reopened"] = invoke(dict(values, reopen=True))
    report.update(snapshot_sha256=digest, upstream_commit=pinned["commit"])
    return report


class Domestic:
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
        self.calls = []

    def player_policy(self, owner):
        from ygl_test_subject.services.player_delivery import PlayerDelivery
        from ygl_test_subject.services.player_source import (
            PlayerReadPolicy,
            PlayerRoleQuery,
        )

        region = GAMES[self.args.profile][2]
        note = (
            "genshin/api/dailyNote"
            if self.args.profile == "genshin"
            else "hkrpg/api/note"
        )
        return PlayerReadPolicy(
            owner,
            "sayu_player_cn",
            "api-takumi-record.mihoyo.com",
            "/game_record/app/" + note,
            "account",
            PlayerRoleQuery("role_id", "server", (region,)),
            PlayerDelivery(
                CARD,
                cookie_names=("account_id", "cookie_token"),
                proof_header="X-Test-Proof",
                exchange_path="/private-exchange",
            ),
        )

    def external_peer(self, policy):
        from tests.fixtures.player_delivery import player_peer
        from tests.fixtures.player_exchange import LiveIssuer

        def exchange(kind, selector, claims):
            grants = {k: list(v) for k, v in claims["exchange_inputs"].items()}
            assert selector in grants[kind]
            self.calls.append(kind)
            if kind == "session":
                assert selector == sha(self.values["ticket"])
                grants["cookie"].append(sha(self.values["issued_session"]))
                return (
                    0,
                    self.values["issued_session"],
                    grants,
                    claims["credential_sha256"],
                )
            assert kind == "cookie"
            return 0, self.values["cookie"], grants, sha(self.serialized)

        issuer = LiveIssuer(self.profile.parent / "issuer.sqlite", exchange)

        def material(target):
            assert target["account"] == ACCOUNT and target["credential_sha256"] == sha(
                self.serialized
            )
            return {
                "account_id": ACCOUNT,
                "cookie_token": self.values["cookie"],
            }, secrets.token_urlsafe(24)

        def response(path, query):
            assert path == CARD and query == {"uid": ACCOUNT}
            return role_response(self.args.profile)

        return player_peer(
            policy, reply=response, material=material, configure_app=issuer.configure
        )

    def confirm(self, peer, session):
        self.peer = peer
        code = peer.confirm(
            session,
            ACCOUNT,
            secrets.token_bytes(32),
            role=PRIMARY_ROLE,
            region=GAMES[self.args.profile][2],
        )
        peer.codes[code][1]["exchange_inputs"] = {
            "session": [sha(self.values["ticket"])],
            "cookie": [sha(self.values["session"])],
        }
        return code

    async def check_restart(self, command, enable, login, binding, digest):
        snapshots = []
        steps = []
        for label, _, text in commands(self.args.profile, self.args.kind, self.values):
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
        assert self.calls == (
            ["session", "cookie"] if self.args.kind == "ticket" else ["cookie"]
        )
        assert steps[0]["status"] == "success"
        assert steps[1]["error"] == "unsupported"
        assert snapshots == [EMPTY, dict(EMPTY, gsuid=1)]
        native_home = self.profile.parent / "native"
        native_home.mkdir()
        original = await asyncio.to_thread(
            run_native, self.args, native_home, binding, self.values
        )
        native_success = "intake_success_text" in original["methods"]
        loader_success = steps[-1]["status"] == "success"
        equivalent = (
            native_success == loader_success and original["tables"][-1] == snapshots[-1]
        )
        assert not equivalent
        return {
            "package": digest,
            "worker": binding[2],
            "upstream": binding[4],
            "reference": REFERENCE_COMMIT,
            "profile": self.args.profile,
            "kind": self.args.kind,
            "same_input": True,
            "equivalent": equivalent,
            "native": original,
            "loader": {
                "steps": steps,
                "http": wire,
                "exchange": self.calls,
                "tables": snapshots,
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
    args = parser.parse_args()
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
