"""Compare a synthetic multi-value overseas session exchange at the original chat entry.

The native process has no network access. Its request objects are inspected
only for the fixed route, test credential and business arguments. The real SDK
uses an independently authorized loopback issuer and destination.
"""

import argparse
import asyncio
import base64
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager, nullcontext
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

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.mys.mys_domestic_enrollment_contract import check_role_index, counts, role_response, run_native, sha
from contracts.media.image_contract_fixture import pixel_signature, set_image_quality
from contracts.mys.mys_native_enrollment import (
    enrolled_rows,
    read_frame,
    write_frame,
    FixtureResponse,
)
from contracts.mys.mys_package_session_fixture import ACCOUNT, UID, account_response
from contracts.support.reference import COMMIT as REFERENCE_COMMIT
from contracts.delivery import player_delivery_contract as delivery
from contracts.accounts import upstream_account_contract as upstream

GAMES = {
    "genshin": ("gs", "genshin/api/dailyNote", "os_usa"),
    "starrail": ("sr", "hkrpg/api/note", "prod_official_usa"),
}
CARD = "/game_record/card/wapi/getGameRecordCard"
REFUSED_NOTE = {"retcode": -100, "message": "test session refused", "data": None}


def fixtures(kind):
    def opaque(prefix):
        return prefix + secrets.token_hex(32)

    return {
        "ticket": secrets.token_hex(20),
        "session": secrets.token_hex(20),
        "initial": opaque("ygls1_"),
        "next": opaque("ygls1_"),
        "login": opaque("v2_ygll1_" if kind == "ticket" else "ygll1_"),
        "cookie": opaque("v2_yglc1_" if kind == "session" else "yglc1_"),
        "alias": secrets.token_hex(10),
        "rejected_input": secrets.token_hex(20),
        "lost_input": secrets.token_hex(20),
    }


def stored(values, kind):
    # Literal contracts for two different upstream token-version mixtures.
    if kind == "ticket" and not values.get("rotated"):
        account = dict(stuid=ACCOUNT, stoken=values["next"], mid=values["alias"])
        if values.get("input_alias"):
            account = dict(mid=values["alias"], stuid=ACCOUNT, stoken=values["next"])
        return dict(
            account_id=ACCOUNT,
            **account,
            ltoken_v2=values["login"],
            ltuid_v2=ACCOUNT,
            ltmid_v2=values["alias"],
            cookie_token=values["cookie"],
        )
    if values.get("renewal"):
        return dict(
            stuid=ACCOUNT, stoken=values["next"], mid=values["alias"],
            ltoken=values["login"], ltuid=ACCOUNT,
            cookie_token_v2=values["cookie"], account_id_v2=ACCOUNT,
            account_mid_v2=values["alias"],
        )
    # Updating a previously supplied mid preserves its original position.
    account = dict(stuid=ACCOUNT, mid=values["alias"])
    if values.get("input_alias"):
        account = dict(mid=values["alias"], stuid=ACCOUNT)
    return dict(
        account_id=ACCOUNT,
        stoken=values["next"],
        **account,
        ltoken=values["login"],
        ltuid=ACCOUNT,
        cookie_token_v2=values["cookie"],
        account_id_v2=ACCOUNT,
        account_mid_v2=values["alias"],
    )


def serialized(fields):
    return ";".join(f"{key}={value}" for key, value in fields.items())


def full_session(values):
    return serialized(dict(stuid=ACCOUNT, stoken=values["next"], mid=values["alias"]))


def intake(kind, values):
    field = "login_ticket" if kind == "ticket" else "stoken"
    text = f"core添加 account_id={ACCOUNT};{field}={values[kind]}"
    if values.get("input_alias") and (kind == "ticket" or values[kind].startswith("v2_")):
        if kind == "session" and values.get("renewal"):
            text = f"core添加 stuid={ACCOUNT};{field}={values[kind]}"
        text += ";mid=" + values["input_alias"]
    return text


def input_selector(values):
    if values.get("input_alias"):
        token = values["initial"] if values["initial"].startswith("v2_") else values["session"]
        return f"stuid={ACCOUNT};stoken={token};mid={values['input_alias']}"
    return values["session"]


def cookie_fields(header):
    return {k: v.value for k, v in SimpleCookie(header).items()}


def check_row(row, actor, adapter, values, kind):
    assert row[:4] == (actor, adapter, values.get("main_role", UID), ACCOUNT)
    assert row[4] == serialized(stored(values, kind))
    assert row[5] == full_session(values)
    return list(cookie_fields(row[4]))


@contextmanager
def earlier_expired_session(files, cookie, game, main_role=UID):
    """Present an expired first row and a valid default for one reopened read."""
    role_field = {"genshin": "uid", "starrail": "sr_uid"}[game]
    owner_header = game == "starrail"
    eligible = []
    for path in files:
        if path.suffix not in (".db", ".sqlite3") or not path.is_file():
            continue
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='gsuser'").fetchone():
                matches = db.execute(
                    f"SELECT id, status FROM gsuser WHERE {role_field}=? AND mys_id=? AND cookie=?",
                    (main_role, ACCOUNT, cookie),
                ).fetchall()
                eligible.extend((path, *row) for row in matches)
    ((path, row_id, status),) = eligible
    assert not status
    with closing(sqlite3.connect(path)) as db:
        columns = [r[1] for r in db.execute("PRAGMA table_info(gsuser)")]
        assert all(name.isidentifier() and name.isascii() for name in columns)
        # Genshin uses the selected default. Star Rail sets the first owner's
        # Cookie in its headers after finding a default; only that Cookie is issued.
        expressions = {"id": ":duplicate", "cookie": "'alternate-fixture-session'"}
        if not owner_header:
            expressions["status"] = "'expired'"
        projection = ", ".join(expressions.get(name, f'"{name}"') for name in columns)
        duplicate = db.execute("SELECT MAX(id)+1 FROM gsuser" if owner_header else
                               "SELECT MIN(id)-1 FROM gsuser").fetchone()[0]
        with db:
            db.execute(f"INSERT INTO gsuser SELECT {projection} FROM gsuser WHERE id=:current",
                       {"current": row_id, "duplicate": duplicate})
            if owner_header:
                assert db.execute("UPDATE gsuser SET status='expired' WHERE id=? AND cookie=?",
                                  (row_id, cookie)).rowcount == 1
        try:
            yield
        finally:
            with db:
                assert db.execute("DELETE FROM gsuser WHERE id=? AND cookie='alternate-fixture-session'",
                                  (duplicate,)).rowcount == 1
                if owner_header:
                    assert db.execute("UPDATE gsuser SET status=? WHERE id=? AND cookie=? AND status='expired'",
                                      (status, row_id, cookie)).rowcount == 1


def preference_steps(game):
    prefix = GAMES[game][0]
    default = "100" if game == "genshin" else "200"
    setting = prefix + "设置体力阈值173"
    return (
        ("unset", setting, "send_config_ev", "请先开启功能", []),
        (
            "enable",
            prefix + "开启体力推送",
            "open_switch_func",
            "开启体力功能",
            [default],
        ),
        ("update", setting, "send_config_ev", "设置体力为173", ["173"]),
        ("disable", prefix + "关闭体力推送", "open_switch_func", "关闭体力功能", []),
        ("removed", setting, "send_config_ev", "请先开启功能", []),
        ("main", prefix + "开启推送", "open_switch_func", "开启推送功能", []),
        ("repeat", prefix + "开启推送", "open_switch_func", "开启推送功能", []),
        ("off", prefix + "关闭推送", "open_switch_func", "关闭推送功能", []),
    )


def preference_values(paths, game):
    prefix = "[原神] " if game == "genshin" else "[星铁] "
    values = []
    switches = 0
    for path in paths:
        if path.suffix not in (".db", ".sqlite3") or not path.is_file():
            continue
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute(
                "select 1 from sqlite_master where lower(name)='subscribe'"
            ).fetchone():
                values.extend(
                    str(row[0])
                    for row in db.execute(
                        "select extra_message from subscribe where task_name=? and uid=? order by id",
                        (prefix + "体力", UID),
                    )
                )
                switches += db.execute(
                    "select count(*) from subscribe where task_name=? and uid=?",
                    (prefix + "推送", UID),
                ).fetchone()[0]
    return dict(thresholds=values, switches=switches)


def document_lines(document, *, require_text=False):
    lines = []
    for block in getattr(document, "ordered_blocks", ()):
        if block.kind == "text":
            lines.append(block.text)
        elif block.kind == "table":
            lines.extend([*block.columns, *(str(c) for row in block.rows for c in row)])
        elif require_text:
            raise ValueError("unexpected preference response block")
    return lines


def result_text(result, *, separator="\n"):
    """Keep original text intact for command replies and read historical SDK tables separately."""
    if hasattr(result, "command_reply"):
        return delivery.private_text(result)
    return separator.join(document_lines(result.document, require_text=True))


def note_fingerprints(note):
    assert note["parts"] and all("text" in part for part in note["parts"])
    text = "".join(part["text"] for part in note["parts"])
    normalized = text.replace("\n", "").strip()
    assert normalized
    return {"note_text_sha256": sha(normalized), "note_raw_sha256": sha(text)}


async def native_handler(libraries, game, kind, values):
    import aiohttp

    prefix, suffix, region = GAMES[game]
    calls = []
    owner_counts = []
    previous = upstream.native
    messages = [
        ("bind", "A", prefix + "绑定UID " + UID),
        (
            "business_error",
            "A",
            intake("session", dict(values, session=values["rejected_input"])),
        ),
        (
            "lost_response",
            "A",
            intake("session", dict(values, session=values["lost_input"])),
        ),
        ("cookie", "A", intake(kind, values)),
        ("status", "A", prefix + "当前状态"),
    ]
    cookies = stored(values, kind)
    if values.get("refresh"):
        messages = [("refresh", "A", "core刷新CK")]
    if values.get("reopen"):
        messages = [messages[-1]]
        if values.get("check_preferences"):
            messages.extend(
                (name, "A", command) for name, command, *_ in preference_steps(game)
            )
        if values.get("check_stored_rejection"):
            messages.extend(
                (label, "A", prefix + "当前状态")
                for label in ("refused_note", "next_note")
            )
        if values.get("mapped_refresh"):
            messages.append(("mapped_refresh", "A", "core刷新CK"))
    active_label = None
    preference_history = []

    @asynccontextmanager
    async def native(*args, **kwargs):
        async with previous(*args, **kwargs) as backend:
            from gsuid_core.utils.api.mys.api import (
                GET_ALL_TOKEN_BY_STOKEN,
                GET_STOKEN_BY_LOGIN_TICKET,
                MIHOYO_BBS_PLAYER_INFO,
            )

            route = {
                GET_ALL_TOKEN_BY_STOKEN.get(True): "exchange",
                GET_STOKEN_BY_LOGIN_TICKET.get(True): "ticket",
                MIHOYO_BBS_PLAYER_INFO.get(True): "card",
                "https://bbs-api-os.hoyolab.com/game_record/" + suffix: "note",
            }
            fallback = aiohttp.ClientSession._request

            async def boundary(session, method, url, **options):
                u = urlsplit(str(url))
                cat = route.get(u._replace(query="").geturl())
                if cat is None:
                    return await fallback(session, method, url, **options)
                headers = options.get("headers", {})
                # Discard signing and device fields without transmitting or copying them.
                fields = cookie_fields(headers.get("Cookie", ""))
                params = options.get("params") or {}
                if cat == "ticket":
                    assert (
                        method == "GET"
                        and not fields
                        and params
                        == dict(
                            login_ticket=values["ticket"], token_types="3", uid=ACCOUNT
                        )
                    )
                    payload = {
                        "retcode": 0,
                        "data": {
                            "list": [{"name": "stoken", "token": values["initial"]}]
                        },
                    }
                elif cat == "exchange":
                    assert method == "POST" and not params
                    assert options["json"] == {"dst_token_types": [1, 2, 4]}
                    if fields == dict(stuid=ACCOUNT, stoken=values["rejected_input"]):
                        calls.append("business_error")
                        return FixtureResponse({"retcode": -100, "message": "rejected"})
                    if fields == dict(stuid=ACCOUNT, stoken=values["lost_input"]):
                        calls.append("lost_response")
                        raise aiohttp.ClientConnectionError("response unavailable")
                    if values.get("refresh"):
                        assert headers["Cookie"] == values["refresh_input"]
                        if values.get("refuse_refresh"):
                            calls.append("refused_refresh")
                            return FixtureResponse({"retcode": -100, "message": "rejected"})
                    else:
                        assert fields == dict(
                            **({"mid": values["input_alias"]} if values.get("input_alias") else {}),
                            stuid=ACCOUNT,
                            stoken=values["initial" if kind == "ticket" else "session"],
                        )
                    payload = {
                        "retcode": 0,
                        "data": {
                            "tokens": [
                                {"token_type": 1, "token": values["next"]},
                                {"token_type": 2, "token": values["login"]},
                                {"token_type": 4, "token": values["cookie"]},
                            ],
                            "user_info": {"mid": values["alias"]},
                        },
                    }
                else:
                    assert method == "GET" and fields == cookies
                    assert params == (
                        dict(uid=ACCOUNT)
                        if cat == "card"
                        else dict(role_id=UID, server=region)
                    )
                    payload = (
                        REFUSED_NOTE
                        if cat == "note" and active_label == "refused_note"
                        else role_response(game, values, UID) if cat == "card"
                        else account_response(u.path, game)
                    )
                calls.append(cat)
                return FixtureResponse(payload)

            with patch.object(aiohttp.ClientSession, "_request", boundary):
                original_send, handlers = backend

                async def observe_send(*args, **kw):
                    nonlocal active_label
                    active_label = messages[args[2]][0]
                    setup = nullcontext()
                    if values.get("expired_first") and values.get("reopen") and active_label == "status":
                        setup = earlier_expired_session(
                            (Path.cwd() / "data").rglob("*"), serialized(cookies),
                            game, values.get("main_role", UID),
                        )
                    with setup:
                        parts = await original_send(*args, **kw)
                    observe_send.diagnostics = original_send.diagnostics
                    owner_counts.append(len(enrolled_rows(Path.cwd(), game)))
                    if (
                        values.get("reopen")
                        and values.get("check_preferences")
                        and active_label not in ("refused_note", "next_note", "mapped_refresh")
                    ):
                        preference_history.append(
                            preference_values((Path.cwd() / "data").rglob("*"), game)
                        )
                    return parts

                observe_send.diagnostics = []
                yield observe_send, handlers

    work = Path.cwd()
    with ExitStack() as stack:
        if values.get("refresh") or (values.get("reopen") and values.get("mapped_refresh")):
            original_trace = upstream.mys_session.handler_trace
            stack.enter_context(patch.object(
                upstream.mys_session, "handler_trace",
                lambda calls: original_trace(calls, extra=("send_refresh_ck_msg",)),
            ))
        if values.get("check_intake_image") and not values.get("reopen"):
            set_image_quality(work / "data", 37)
            original_compact = upstream.compact

            def observe_part(kind, data):
                part = original_compact(kind, data)
                if kind == "image":
                    part["pixels"] = pixel_signature(base64.b64decode(data.removeprefix("base64://"), validate=True))
                return part

            stack.enter_context(patch.object(upstream, "compact", observe_part))
        stack.enter_context(patch.object(upstream, "native", native))
        stack.enter_context(
            patch.object(upstream.mys_session, "scenarios", lambda *a, **kw: messages)
        )
        result = await upstream.child(
            game,
            "native",
            work,
            libraries,
            stack,
            {"phase": "initialize", "finished": [], "logged_errors": []},
            True,
        )
    if "main_role" in values:
        check_role_index((work / "data").rglob("*"), game, values, UID)
    if values.get("refresh"):
        case, = result["cases"]
        assert any(h.endswith(".send_refresh_ck_msg") for h in case["executed_handlers"])
        assert all("text" in p for p in case["parts"])
        text = "".join(p["text"] for p in case["parts"])
        refused = values.get("refuse_refresh")
        assert ("成功刷新CK0个" if refused else "成功刷新CK1个") in text
        assert calls == (["refused_refresh"] if refused else ["exchange", "card"])
        row, = enrolled_rows(work, game)
        keys = check_row(row, "A", "onebot", values, kind)
        tables = counts((work / "data").rglob("*"))
        assert tables == dict(gsuid=1 if refused else 2, gsuser=1, gscache=0)
        return dict(text=sha(text), tables=tables, calls=calls, cookie_fields=keys)
    if values.get("reopen"):
        note, *preferences = result["cases"]
        expected_calls = 1
        note_sequence = {}
        refresh = {}
        if values.get("mapped_refresh"):
            summary = preferences.pop()
            assert summary["case"] == "mapped_refresh"
            assert any(h.endswith(".send_refresh_ck_msg") for h in summary["executed_handlers"])
            text = "".join(p["text"] for p in summary["parts"])
            assert "成功刷新CK0个！跳过1个!" in text
            refresh["mapped_refresh"] = sha(text)
        if values.get("check_stored_rejection"):
            expected_calls += 2
            preferences, sequence = preferences[:-2], preferences[-2:]
            for label, case in zip(
                ("refused_note", "next_note"), sequence, strict=True
            ):
                assert case["case"] == label and any(
                    h.endswith(".send_daily_info") for h in case["executed_handlers"]
                )
                assert case["parts"] and all("text" in part for part in case["parts"])
                note_sequence[label] = sha(
                    "".join(part["text"] for part in case["parts"])
                )
            normal = sha("".join(part["text"] for part in note["parts"]))
            assert (
                note_sequence["refused_note"] != normal
                and note_sequence["next_note"] == normal
            )
        assert calls == ["note"] * expected_calls and owner_counts == [1] * len(
            result["cases"]
        )
        steps = preference_steps(game) if values.get("check_preferences") else ()
        if steps:
            assert preference_history[0] == dict(thresholds=[], switches=0)
        observed = {}
        for step, case, rows in zip(
            steps, preferences, preference_history[1:], strict=True
        ):
            name, _, handler, expected, thresholds = step
            assert any(h.endswith("." + handler) for h in case["executed_handlers"]), (
                name
            )
            assert all("text" in part for part in case["parts"]), name
            content = "".join(part["text"] for part in case["parts"])
            assert expected in content and rows["thresholds"] == thresholds, name
            assert rows["switches"] == int(name in ("main", "repeat")), name
            observed[name] = dict(text_sha256=sha(content), **rows)
        assert any(
            name.endswith(".send_daily_info") for name in note["executed_handlers"]
        )
        (row,) = enrolled_rows(work, game)
        check_row(row, "A", "onebot", values, kind)
        return {
            "calls": calls,
            "rows": 1,
            **refresh,
            **note_fingerprints(note),
            **({"preferences": observed} if steps else {}),
            **({"note_sequence": note_sequence} if note_sequence else {}),
        }
    bind, refused, lost, enroll, note = result["cases"]
    assert all("error" not in r for r in (bind, refused, lost, enroll, note))
    assert any(x.endswith(".send_add_ck_msg") for x in enroll["executed_handlers"])
    assert calls.count("business_error") == 1 and calls.count("lost_response") >= 1
    assert owner_counts == [0, 0, 0, 1, 1]
    assert [c for c in calls if c not in ("business_error", "lost_response")] == (
        (["ticket"] if kind == "ticket" else []) + ["exchange", "card", "note"]
    )
    (row,) = enrolled_rows(work, game)
    keys = check_row(row, "A", "onebot", values, kind)
    assert len([p for p in enroll["parts"] if "image_bytes" in p]) == 1
    return {
        "calls": calls,
        "owner_rows_after_each_event": owner_counts,
        "lost_response_attempts": calls.count("lost_response"),
        "cookie_fields": keys,
        "rows": 1,
        "session_fields": ["stuid", "stoken", "mid"],
        **note_fingerprints(note),
        "intake_images": 1,
        **({"intake_image": next(p["pixels"] for p in enroll["parts"] if "pixels" in p)}
           if values.get("check_intake_image") else {}),
    }


def native_main():
    with os.fdopen(os.dup(1), "wb") as wire, open(os.devnull, "wb") as quiet:
        os.dup2(quiet.fileno(), 1)
        os.dup2(quiet.fileno(), 2)
        try:
            report = asyncio.run(
                native_handler(
                    Path(sys.argv[2]),
                    sys.argv[3],
                    sys.argv[4],
                    read_frame(sys.stdin.buffer),
                )
            )
        except Exception as exc:
            import traceback

            write_frame(
                wire,
                {
                    "error": type(exc).__name__,
                    "stage": [
                        [s.name, s.lineno]
                        for s in traceback.extract_tb(exc.__traceback__)[-4:]
                    ],
                },
            )
            return
        write_frame(wire, report)


class Multiple:
    native_reference = REFERENCE_COMMIT
    worker_script = str(Path(__file__).resolve())

    def __init__(self, args, root, values):
        self.args, self.root, self.values = args, root, values
        self.profile = root / "profile"
        if values.get("check_intake_image"):
            set_image_quality(self.profile / "resources", 37)
        self.intake_images = {}
        self.fields = stored(values, args.kind)
        self.note = "/game_record/" + GAMES[args.profile][1]
        self.region = GAMES[args.profile][2]
        self.failed = values["rejected_input"]
        self.unknown = values["lost_input"]
        self.accepted = []
        self.refreshing = False
        self.refuse_refresh = False
        self.refuse_note = False
        self.grant_role = values.get("main_role", UID)
        self.grant_region = values.get("main_region", self.region)
        self.change_mapping = False
        self.initial_digest = sha(secrets.token_hex(20))

    async def observe_result(self, services, context, result):
        if not self.values.get("check_intake_image") or hasattr(result, "command_reply") or result.document is None:
            return
        from yomihime_game_link_sdk import CacheVisibility

        for block in result.document.ordered_blocks:
            if block.kind == "image":
                assert block.visibility.value == "private"
                scope = await services.scopes.bind(context)
                content = await scope.resources.read(block.asset_id, visibility=CacheVisibility.USER)
                self.intake_images[block.asset_id] = pixel_signature(content)

    def player_policy(self, owner):
        from ygl_test_subject.services.player_source import (
            PlayerReadPolicy,
            PlayerRoleQuery,
        )
        from ygl_test_subject.services.player_delivery import (
            PlayerApplicationHeaders,
            PlayerDelivery,
            PlayerExchangeSchema,
        )

        role_headers = None
        if self.args.profile == "starrail" and not self.args.without_device_profile:
            from contracts.mys.mys_role_card_contract import application_constants

            static = application_constants(True)
            static.update({"x-rpc-device_model": "Mi 10", "x-rpc-sys_version": "13"})
            role_headers = PlayerApplicationHeaders(
                tuple(static.items()), issuer_device=True
            )
        profiles = ()
        if self.values.get("renewal"):
            rotated = stored({**self.values, **self.values["renewal"]}, self.args.kind)
            if tuple(rotated) != tuple(self.fields):
                profiles = (tuple(rotated),)
        regions = (self.region,)
        if "main_region" in self.values:
            regions += (self.values["main_region"],)
        return PlayerReadPolicy(
            owner,
            "sayu_player_os",
            "bbs-api-os.hoyolab.com",
            self.note,
            "account",
            PlayerRoleQuery("role_id", "server", regions),
            PlayerDelivery(
                CARD,
                cookie_names=tuple(self.fields),
                additional_cookie_profiles=profiles,
                proof_header="DS" if role_headers else "X-Test-Proof",
                role_headers=role_headers,
                exchange_path="/private-exchange",
                exchange_fields=PlayerExchangeSchema(
                    territory="os",
                    kind="cookie",
                    required=("cookie",),
                    optional=("session", "login"),
                    account_alias=True,
                ),
            ),
        )

    def issue(self, kind, selector, claims):
        inputs = {k: list(v) for k, v in claims["exchange_inputs"].items()}
        assert selector in inputs[kind]
        self.accepted.append((kind, selector))
        if kind == "session":
            assert selector == sha(self.values["ticket"])
            if not self.values.get("input_alias"):
                inputs["cookie"].append(sha(self.values["initial"]))
            return 0, self.values["initial"], inputs, claims["credential_sha256"]
        assert kind == "cookie"
        if selector == sha(self.failed) or (
            self.refuse_refresh and selector == sha(self.values["refresh_input"])
        ):
            return (
                -100,
                {"fields": [], "account_alias": None},
                inputs,
                claims["credential_sha256"],
            )
        assert selector in {
            sha(self.unknown),
            sha(self.values["initial"]),
            sha(self.selector),
        }
        fields = [
            {
                "purpose": purpose,
                "version": 2 if self.values[key].startswith("v2_") else 1,
                "reference": self.values[key],
            }
            for purpose, key in (
                ("session", "next"),
                ("login", "login"),
                ("cookie", "cookie"),
            )
        ]
        return (
            0,
            {"fields": fields, "account_alias": self.values["alias"]},
            inputs,
            sha(serialized(self.fields)),
        )

    def external_peer(self, policy):
        from tests.fixtures.player_delivery import player_peer
        from tests.fixtures.player_exchange import LiveIssuer

        self.issuer = LiveIssuer(self.root / "issuer.sqlite", self.issue)

        def material(target):
            assert target["account"] == ACCOUNT and target["credential_sha256"] == sha(
                serialized(self.fields)
            )
            return self.fields.copy(), secrets.token_urlsafe(32)

        def reply(path, query):
            assert path in (self.note, CARD)
            assert query == (
                {"role_id": UID, "server": self.region}
                if path == self.note
                else {"uid": ACCOUNT}
            )
            if path == self.note and self.refuse_note:
                return REFUSED_NOTE
            if path == self.note and self.change_mapping:
                with closing(sqlite3.connect(self.owner_database("alice")[0])) as db:
                    count = db.execute(
                        "UPDATE gsuid SET uid_1=NULL WHERE main_uid=? AND uid_1=?",
                        (self.values["main_role"], UID),
                    ).rowcount
                    assert count == 1
                    db.commit()
                self.change_mapping = False
            if path == CARD:
                return role_response(self.args.profile, self.values, UID)
            return account_response(path, self.args.profile)

        return player_peer(
            policy, reply=reply, material=material, configure_app=self.issuer.configure
        )

    @property
    def selector(self):
        if self.refreshing:
            return self.values["refresh_input"]
        return input_selector(self.values)

    def confirm(self, peer, sid):
        self.peer = peer
        if self.args.profile == "starrail" and not self.args.without_device_profile:
            from contracts.mys.mys_reference_contract import registered_fixture_device

            peer.device_for_account = registered_fixture_device
        token = peer.confirm(
            sid, ACCOUNT, secrets.token_bytes(20), role=self.grant_role, region=self.grant_region
        )
        claims = peer.codes[token][1]
        claims.update(
            credential_sha256=self.initial_digest,
            exchange_account_alias=self.values["alias"],
            exchange_inputs={
                "cookie": [
                    sha(x) for x in (self.selector, self.failed, self.unknown)
                ],
                "session": [sha(self.values["ticket"])],
            },
        )
        return token

    def owner_database(self, actor):
        state = sys.modules["sayu_player_fixture_state"]
        (identity,) = [
            v for k, v in state.identities.items() if k.endswith(":" + actor)
        ]
        who, adapter = identity["actor_id"], identity["adapter_id"]
        db = (
            self.profile
            / "orm"
            / (sha(json.dumps([adapter, who], ensure_ascii=True)) + ".sqlite3")
        )
        return db, who, adapter

    def rows(self, actor):
        db, who, adapter = self.owner_database(actor)
        if not db.exists():
            return []
        field = "uid" if self.args.profile == "genshin" else "sr_uid"
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            if not conn.execute(
                "select 1 from sqlite_master where name='gsuser'"
            ).fetchone():
                return []
            rows = conn.execute(
                f"select user_id,bot_id,{field},mys_id,cookie,stoken from gsuser"
            ).fetchall()
        return [check_row(r, who, adapter, self.values, self.args.kind) for r in rows]

    async def refresh_owner(self, command, enable, login, original):
        self.refreshing = True
        observed = {}
        for step in ("refusal", "refresh"):
            assert (await command("fixture-revoke")).status.value == "success"
            self.refuse_refresh = step == "refusal"
            if not self.refuse_refresh:
                self.values.update(self.values["renewal"])
                self.fields = stored(self.values, self.args.kind)
            await login()
            before = len(self.peer.receipts)
            count = len(self.accepted)
            reply = await command("core刷新CK")
            assert reply.status.value == "success"
            assert self.accepted[count:] == [("cookie", sha(self.values["refresh_input"]))]
            reads = [r[:2] for r in self.peer.receipts[before:]]
            assert [tuple(r) for r in reads] == (
                [] if self.refuse_refresh else [("material", CARD), ("resource", CARD)]
            )
            text = result_text(reply)
            tables = counts([self.owner_database("alice")[0]])
            assert original[step]["text"] == sha(text) and original[step]["tables"] == tables
            assert self.rows("alice") == [original[step]["cookie_fields"]] and not self.rows("bob")
            observed[step] = dict(text=sha(text), tables=tables, card_reads=len(reads) // 2)
            await enable(False)
            await enable(True)
            assert self.rows("alice") == [original[step]["cookie_fields"]]
        return observed

    async def check_restart(self, command, enable, login, binding, digest):
        kind, game = self.args.kind, self.args.profile
        work = self.root / "native"
        work.mkdir()
        original = await asyncio.to_thread(
            run_native,
            self.args,
            work,
            binding,
            self.values,
            child_script=__file__,
            reopen=True,
            # Match the isolated worker's library search path. On Windows an
            # unrelated system FriBidi DLL changes Pillow's text layout engine.
            inherit_path=not self.values.get("check_intake_image"),
        )
        assert "error" not in original, original
        for step in ("refusal", "refresh", "reopened"):
            assert "error" not in original.get(step, {}), original[step]
        assert original["reopened"]["note_text_sha256"] == original["note_text_sha256"]
        assert original["reopened"]["note_raw_sha256"] == original["note_raw_sha256"]
        prefix = GAMES[game][0]
        for actor in ("alice", "bob"):
            assert (
                await command(prefix + "绑定UID " + UID, actor)
            ).status.value == "success"

        def calls():
            return [r[1] for r in self.peer.receipts if r[0] == "resource"]

        other = await command(intake(kind, self.values), "bob")
        assert (
            other.status.value == "error" and not self.rows("bob") and not self.accepted
        )
        if self.args.expect_legacy:
            assert kind == "session", (
                "Use a direct session to isolate the legacy exchange."
            )
            legacy = await command(intake(kind, self.values))
            assert legacy.status.value == "error"
            assert self.accepted == [] and calls() == [] and self.rows("alice") == []
            return dict(
                package=digest,
                worker=binding[2],
                source=binding[4],
                profile=game,
                kind=kind,
                native=original,
                equivalent=False,
                legacy_scalar_denied=True,
                exchanges=0,
                role_reads=0,
                rows=0,
            )
        denied = await command(
            intake("session", dict(self.values, session=self.failed))
        )
        assert (
            not calls()
            and not self.rows("alice")
            and self.accepted == [("cookie", sha(self.failed))]
        )
        if self.values.get("input_alias"):
            changed = dict(self.values, input_alias="other-" + self.values["input_alias"])
            assert (await command(intake(kind, changed))).status.value == "error"
            assert not calls() and not self.rows("alice")
            expected = [("cookie", sha(self.failed))]
            if kind == "ticket":
                expected.append(("session", sha(self.values["ticket"])))
            assert self.accepted == expected
        result = await command(intake(kind, self.values))
        if kind == "ticket":
            assert self.accepted.count(("session", sha(self.values["ticket"]))) == 1
        with closing(
            sqlite3.connect(self.issuer.database.as_uri() + "?mode=ro", uri=True)
        ) as db:
            receipt_lengths = [
                n
                for (n,) in db.execute(
                    "SELECT length(receipt) FROM exchanges WHERE receipt IS NOT NULL"
                )
            ]
        if result.status.value != "success":
            self.args.output.write_text(
                json.dumps(
                    dict(
                        phase="intake",
                        status=result.status.value,
                        issuer_operation_count=len(self.accepted),
                        receipt_lengths=receipt_lengths,
                        resource_calls=calls(),
                        worker=binding[2],
                        package=digest,
                        native=original,
                    ),
                    indent=2,
                ),
                encoding="utf8",
            )
        assert result.status.value == "success", (
            "intake",
            result.status.value,
            getattr(result.error, "code", None),
            [k for k, _ in self.accepted],
            calls(),
            receipt_lengths,
        )
        assert calls() == [CARD]
        if hasattr(result, "command_reply"):
            from contracts.mys.mys_reference_contract import private_frame_image

            image_bytes = private_frame_image(result)
            if self.values.get("check_intake_image"):
                intake_image = pixel_signature(image_bytes)
        else:
            (block,) = result.document.ordered_blocks
            assert block.kind == "image"
            if self.values.get("check_intake_image"):
                intake_image = self.intake_images[block.asset_id]
        if self.values.get("check_intake_image"):
            assert intake_image == original["intake_image"], ("role enrollment image", intake_image, original["intake_image"])
        assert self.rows("alice") == [original["cookie_fields"]] and not self.rows(
            "bob"
        )
        await enable(False)
        await enable(True)
        assert self.rows("alice") == [original["cookie_fields"]]
        if "main_role" in self.values:
            db = self.owner_database("alice")[0]
            check_role_index([db], game, self.values, UID)
            self.initial_digest = sha(serialized(self.fields))
            before = len(self.peer.receipts)
            # Start with the main-role grant. Isolate wrong-role and
            # wrong-region failures before granting the requested pair.
            for target, region in (
                (self.grant_role, self.region), (UID, self.grant_region), (UID, self.region),
            ):
                denied_role = await command(prefix + "当前状态")
                assert denied_role.status.value == "error"
                assert len(self.peer.receipts) == before
                assert (await command("fixture-revoke")).status.value == "success"
                self.grant_role, self.grant_region = target, region
                await login()
            await command(prefix + "当前状态", "bob")
            assert len(self.peer.receipts) == before and not self.rows("bob")
        renewal = None
        current_keys = original["cookie_fields"]
        if self.values.get("renewal"):
            renewal = await self.refresh_owner(command, enable, login, original)
            current_keys = original["refresh"]["cookie_fields"]
        setup = nullcontext()
        if self.values.get("expired_first"):
            setup = earlier_expired_session(
                [self.owner_database("alice")[0]], serialized(stored(self.values, kind)),
                game, self.values.get("main_role", UID),
            )
        before_note = len(calls())
        with setup:
            note = await command(prefix + "当前状态")
        if hasattr(note, "command_reply"):
            if note.status.value == "success":
                match = sha(delivery.private_text(note)) == original["note_raw_sha256"]
            else:
                assert note.status.value == "error" and note.command_reply is None and note.document is None
                match = False
        else:
            text = "".join(document_lines(note.document))
            match = sha(text.replace("\n", "").strip()) == original["note_text_sha256"]
        # A deployment may separately require a trusted device-bearing application profile.
        note_reads = calls()[before_note:]
        requested_note = self.note in note_reads
        if self.values.get("expired_first") and not self.args.without_device_profile:
            assert note_reads == [self.note] and match, (
                "expired-first status", len(note_reads), requested_note, match
            )
        if game == "starrail" and self.args.without_device_profile:
            assert not requested_note and not match
        else:
            assert requested_note and note.status.value == "success" and match
        preferences = {}
        if self.values.get("check_preferences"):
            before_preferences = list(calls())
            for name, text, *_ in preference_steps(game):
                if name in ("update", "disable", "removed", "repeat", "off"):
                    await enable(False)
                    await enable(True)
                reply = await command(text)
                content = result_text(reply)
                actual = dict(
                    text_sha256=sha(content),
                    **preference_values([self.owner_database("alice")[0]], game),
                )
                assert preference_values([self.owner_database("bob")[0]], game) == dict(
                    thresholds=[], switches=0
                )
                expected = original["reopened"]["preferences"][name]
                preferences[name] = dict(
                    **actual,
                    status=reply.status.value,
                    error=reply.error.code.value if reply.error else None,
                    equivalent=reply.status.value == "success" and actual == expected,
                )
            assert calls() == before_preferences
        note_sequence = {}
        if self.values.get("check_stored_rejection"):
            for label in ("refused_note", "next_note"):
                self.refuse_note = label == "refused_note"
                before = len(calls())
                reply = await command(prefix + "当前状态")
                body = result_text(reply)
                assert calls()[before:] == [self.note], label
                assert self.rows("alice") == [
                    current_keys
                ] and not self.rows("bob")
                note_sequence[label] = dict(
                    status=reply.status.value,
                    text_sha256=sha(body),
                    equivalent=reply.status.value == "success"
                    and sha(body) == original["reopened"]["note_sequence"][label],
                )
        if "main_role" in self.values:
            if self.values.get("mapped_refresh"):
                # Native refresh selects by the exact bound role. It does
                # not resolve the alias used by the record query API.
                before = len(self.peer.receipts), len(self.accepted)
                summary = await command("core刷新CK")
                assert summary.status.value == "success"
                text = result_text(summary)
                assert sha(text) == original["reopened"]["mapped_refresh"]
                assert before == (len(self.peer.receipts), len(self.accepted))
                assert self.rows("alice") == [current_keys]
                check_role_index([db], game, self.values, UID)
            # Remove the mapping while the resource response is pending.
            self.change_mapping = True
            before = len(calls())
            pending = await command(prefix + "当前状态")
            assert not self.change_mapping and calls()[before:] == [self.note]
            assert pending.status.value == "error"
            await enable(False)
            await enable(True)
            await command(prefix + "当前状态")
            assert len(calls()) == before + 1
        self.issuer.unconfirmed = True
        before = len(calls())
        unknown = await command(
            intake("session", dict(self.values, session=self.unknown))
        )
        self.issuer.unconfirmed = False
        assert unknown.status.value == "error" and len(calls()) == before
        assert self.accepted.count(("cookie", sha(self.unknown))) == 1
        await enable(False)
        await enable(True)
        repeated = await command(
            intake("session", dict(self.values, session=self.unknown))
        )
        assert (
            repeated.status.value == "error"
            and self.accepted.count(("cookie", sha(self.unknown))) == 1
        )
        assert self.rows("alice") == [current_keys] and not self.rows(
            "bob"
        )
        return dict(
            package=digest,
            worker=binding[2],
            source=binding[4],
            core=self.args.core_commit,
            reference=REFERENCE_COMMIT,
            native=original,
            profile=game,
            kind=kind,
            result_fields=["session", "login", "cookie"],
            issuer_receipt_lengths=receipt_lengths,
            alias_matches=True,
            changed_alias_blocked_before_exchange=kind == "session" and bool(self.values.get("input_alias")),
            changed_alias_blocked_before_cookie=bool(self.values.get("input_alias")),
            ticket_exchanges=sum(k == "session" for k, _ in self.accepted),
            cookie_layout_changed=current_keys != original["cookie_fields"],
            **(dict(mapped_role=True, blocked_role_grants=3, stale_role_withheld=True)
               if "main_role" in self.values else {}),
            **(dict(mapped_refresh_skipped_without_exchange=True)
               if self.values.get("mapped_refresh") else {}),
            **({"owner_renewal": renewal} if renewal else {}),
            role_card_delivered=True,
            reopened_owner_rows=1,
            other_rows=0,
            rejected_issuer_code=-100,
            denied_chat_delivery=denied.status.value,
            unknown_result=unknown.status.value,
            unknown_submissions=1,
            stored_note_requested=requested_note,
            stored_note_matches=match,
            **({"expired_first_role_reads": len(note_reads)} if self.values.get("expired_first") else {}),
            stored_note_status=note.status.value,
            **({"intake_image": intake_image} if self.values.get("check_intake_image") else {}),
            **({"stored_session_preferences": preferences} if preferences else {}),
            **({"stored_note_sequence": note_sequence} if note_sequence else {}),
        )


async def check_pair(args, root, values):
    assert args.core and args.core_commit and args.native
    head = subprocess.check_output(
        ["git", "-C", str(args.core), "rev-parse", "HEAD"], text=True
    ).strip()
    assert head == args.core_commit
    subprocess.run(["git", "-C", str(args.core), "diff", "--quiet", "HEAD"], check=True)
    args.source = "sayu_player_os"
    report = await delivery.check(args, root, Multiple(args, root, values))
    report["core"] = head
    report["core_clean_required"] = True
    if args.core_archive_sha256:
        report["core_archive_sha256"] = args.core_archive_sha256
    return report


def binding_for(args):
    import ast
    from zipfile import ZipFile

    with args.package.open("rb") as source:
        assert hashlib.file_digest(source, "sha256").hexdigest() == args.sha256
        source.seek(0)
        with ZipFile(source) as archive:
            definitions = ast.parse(
                archive.read("packages/sayu_loader/sayu/runtime.py")
            )
            mapping = ast.literal_eval(definitions.body[0].value)
    return mapping[args.profile]


def main():
    if sys.argv[1:2] == ["--native-child"]:
        native_main()
        return
    if sys.argv[1:2] == ["--worker-child"]:
        return delivery.offline_worker(*sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("package", "reference-source", "native-python", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=tuple(GAMES), required=True)
    parser.add_argument("--kind", choices=("ticket", "session"), required=True)
    parser.add_argument(
        "--check-stored-rejection",
        action="store_true",
        help="Compare a refused status read and a fresh successful read with the same stored session.",
    )
    parser.add_argument("--native-only", action="store_true")
    parser.add_argument("--v2", action="store_true", help="Use an alias-bound v2 session.")
    parser.add_argument("--mapped-role", action="store_true",
                        help="Bind a secondary role and store a main role in another region.")
    parser.add_argument("--refresh", action="store_true",
                        help="Compare refresh after reopen, including exact-role lookup on mapped roles.")
    parser.add_argument("--check-intake-image", action="store_true",
                        help="compare the native enrollment card pixels with the private SDK image at JPEG quality 37")
    parser.add_argument("--expired-first", action="store_true",
                        help="compare the default and the original handler's headers when the first role session is expired")
    parser.add_argument(
        "--check-preferences",
        action="store_true",
        help="Compare owner preference commands after reopening. Write all observations before failing on a difference.",
    )
    parser.add_argument(
        "--without-device-profile",
        action="store_true",
        help="Exercise the Star Rail stored-read denial without the independent fixture device grant.",
    )
    parser.add_argument(
        "--expect-legacy",
        action="store_true",
        help="Assert legacy scalar rejection under the structured grant.",
    )
    parser.add_argument("--core", type=Path)
    parser.add_argument("--core-commit")
    delivery.add_core_archive_options(parser)
    parser.add_argument("--native", type=Path)
    args = parser.parse_args()
    if (args.expired_first or args.check_intake_image) and args.expect_legacy:
        parser.error("the stored session and intake image comparisons require successful enrollment")
    if args.check_stored_rejection and (
        args.expect_legacy or args.without_device_profile
    ):
        parser.error(
            "stored rejection comparison requires the authorized status-read fixture"
        )
    if args.check_preferences and args.expect_legacy:
        parser.error("preference comparison requires a successful enrollment")
    values = fixtures(args.kind)
    if args.mapped_role:
        values.update(
            first_role="8" + UID[1:], main_role="7" + UID[1:],
            main_region="os_euro" if args.profile == "genshin" else "prod_official_euro",
        )
    if args.v2:
        key = "initial" if args.kind == "ticket" else "session"
        values[key] = "v2_" + values[key]
        values["input_alias"] = values["alias"]
    if args.refresh and args.mapped_role:
        values["mapped_refresh"] = True
    elif args.refresh:
        if not args.v2 or args.expect_legacy or args.without_device_profile:
            parser.error("refresh requires an authorized v2 session")
        values["next"] = "v2_" + values["next"]
        values["refresh_input"] = full_session(values)
        values["renewal"] = {
            "rotated": True,
            "next": "v2_ygls1_" + secrets.token_hex(32),
            "cookie": "v2_yglc1_" + secrets.token_hex(32),
            "login": "ygll1_" + secrets.token_hex(32),
        }
    values["check_intake_image"] = args.check_intake_image
    values["expired_first"] = args.expired_first
    values["check_preferences"] = args.check_preferences
    values["check_stored_rejection"] = args.check_stored_rejection
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        if args.native_only:
            native = run_native(
                args,
                root,
                binding_for(args),
                values,
                child_script=__file__,
                reopen=True,
                inherit_path=not args.check_intake_image,
            )
            assert "error" not in native, native
            assert native["reopened"]["note_text_sha256"] == native["note_text_sha256"]
            assert native["reopened"]["note_raw_sha256"] == native["note_raw_sha256"]
            report = {
                "native": native,
                "reference": REFERENCE_COMMIT,
                "native_only": True,
            }
        else:
            report = asyncio.run(check_pair(args, root, values))
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8"
    )

    if any(
        not item["equivalent"]
        for item in report.get("stored_note_sequence", {}).values()
    ):
        raise SystemExit("Stored status read differs. See the comparison receipt.")
    if any(
        not item["equivalent"]
        for item in report.get("stored_session_preferences", {}).values()
    ):
        raise SystemExit(
            "Stored preference behavior differs. See the comparison receipt."
        )


if __name__ == "__main__":
    main()
