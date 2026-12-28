"""Original monthly readers with identical synthetic rows on native and packaged hosts.

Native --mys-stored selects the mainland row, --mys-session the overseas row.
The packaged run reads the selected territory from the native receipt.
"""

import argparse
import asyncio
from datetime import datetime
from functools import partial
from hashlib import sha256
from http.cookies import SimpleCookie
import json
from pathlib import Path
import re
import runpy
import shutil
import sys
import tempfile
from urllib.parse import urlsplit

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.mys.fixture_role_ids import NOTE_DEVICE, NOTE_FP, PRIMARY_ROLE
from contracts.support.reference import COMMIT, verified_cases
from contracts.mys import mys_package_session_fixture as session
from contracts.mys.mys_role_card_contract import application_constants
from contracts.mys.mys_multi_exchange_contract import document_lines
from contracts.delivery.player_delivery_contract import ROOT, add_core_archive_options, check, private_text

SEED = ROOT / "tests/player_fixture/cn_note_seed.py"
OWNER_CASES = ("first", "repeat", "refused", "recovered")
REFUSAL = -777
GAMES = {
    "genshin": ("gs", "GenshinUID", "cn_gf01", "os_usa"),
    "starrail": ("sr", "StarRailUID", "prod_gf_cn", "prod_official_usa"),
}


class Ledger:
    account, token = session.ACCOUNT, session.COOKIE
    forward_role = forward_proof = True
    device = True

    def __init__(self, key, overseas):
        self.key, self.overseas = key, overseas
        self.prefix, self.package, domestic, international = GAMES[key]
        self.test_uid = session.UID if overseas else PRIMARY_ROLE
        self.region = international if overseas else domestic
        self.seed = "fixtureledgerrole " + self.test_uid
        self.bind = self.prefix + "绑定UID " + self.test_uid
        self.command = self.prefix + "每月统计"
        self.request_id = key == "genshin" and not overseas
        self.constants = application_constants(overseas)
        self.role_keys = ("uid", "region")
        if key == "starrail":
            self.source = "sayu_sr_ledger"
            self.host = "api-takumi.mihoyo.com"
            self.role_path = "/event/srledger/month_info"
            self.extra = {"month": datetime.now().month}
            self.constants.update({"x-rpc-device_model": "Mi 10", "x-rpc-sys_version": "13"})
        else:
            self.extra = {"act_id": "e202009291139501", "month": "0"}
            if overseas:
                self.source = "sayu_gs_ledger_os"
                self.host = "sg-hk4e-api.hoyolab.com"
                self.role_path = "/event/ysledgeros/month_info"
            else:
                self.source = "sayu_gs_ledger_cn"
                self.host = "hk4e-api.mihoyo.com"
                self.role_path = "/event/ys_ledger/monthInfo"
                self.role_keys = ("bind_uid", "bind_region")
                self.extra.update(
                    bbs_presentation_style="fullscreen", bbs_auth_required="true",
                    utm_source="bbs", utm_medium="mys", utm_campaign="icon",
                )
        self.role_arguments = tuple((k, str(v)) for k, v in self.extra.items())
        self.query = dict(zip(self.role_keys, (self.test_uid, self.region)))
        self.query.update(self.extra)
        self.identifiers = set()
        self.reads = 0
        self.seeding = True
        self.wrong_role = True
        self.messages = []
        self.message_port = self

    def renderer(self):
        from ygl_test_subject.presentation.rendering import GenericDisplayRenderer, RenderingBounds

        return GenericDisplayRenderer(RenderingBounds(3000, 100, 32, 50, 1, 1, 1, 32, 8))

    async def send(self, target, payload):
        from tests.services.test_admin_operations import _MessagePort

        self.messages.append(payload)
        return await _MessagePort().send(target, payload)

    def observe_route(self, outcome):
        self.route = outcome.output

    @property
    def delivery_count(self):
        return len(getattr(self, "deliveries", self.messages))

    def delivered_text(self, result, before):
        """Read the plugin text after checking the active SDK's delivery path."""
        assert result.status.value == "success"
        assert self.route.status.value == "sent" and self.route.receipt is not None
        if hasattr(result, "command_reply"):
            # player_delivery_contract already matched every part to the adapter chain.
            assert len(self.deliveries) == before + 1
            return private_text(result)
        assert result.document.privacy.value == "private"
        (rendered,) = self.messages[before:]
        prefix = f"Sayu Loader\n{self.key}\n"
        assert rendered.text.startswith(prefix) and not rendered.resource_ids
        return rendered.text[len(prefix):]

    async def command_text(self, command, text, who="alice"):
        before = self.delivery_count
        result = await command(text, who)
        return self.delivered_text(result, before)

    def response(self):
        self.reads += 1
        if OWNER_CASES[self.reads - 1] == "refused":
            return {"retcode": REFUSAL, "data": None}
        current = self.reads + 101
        if self.key == "starrail":
            day = dict(current_hcoin=current, current_rails_pass=7, last_hcoin=81, last_rails_pass=3)
            month = dict(current_hcoin=321, current_rails_pass=12, last_hcoin=310,
                         last_rails_pass=16, hcoin_rate=1, rails_rate=2)
            extra = dict(
                uid=self.test_uid, region=self.region, login_flag=True,
                optional_month=["1"], month="1", data_month="1", version="1", start_month="1",
                data_text=dict(type="summary", key="month", mi18n_key="fixture"),
            )
        else:
            day = dict(current_primogems=current, current_mora=4444, last_primogems=81, last_mora=3333)
            month = dict(current_primogems=321, current_mora=5555, last_primogems=310, last_mora=6666)
            extra = {"nickname": "Fixture"}
        month["group_by"] = [dict(action="event", action_name="event", num=321, percent=100)]
        return {"retcode": 0, "data": dict(day_data=day, month_data=month, **extra)}

    def headers(self, headers):
        values = {k.lower(): v for k, v in headers.items()}
        if self.forward_proof:
            assert values["ds"]
        else:
            assert "ds" not in values
        cookies = SimpleCookie(values["cookie"])
        assert {k: v.value for k, v in cookies.items()} == {
            "cookie_token": self.token, "account_id": self.account,
        }
        expected = {k.lower(): v for k, v in self.constants.items()}
        if self.request_id:
            identifier = values.pop("x-rpc-device_id")
            assert re.fullmatch("[0-9A-F]{32}", identifier)
            assert identifier not in self.identifiers
            self.identifiers.add(identifier)
        elif self.device:
            expected.update({"x-rpc-device_id": NOTE_DEVICE, "x-rpc-device_fp": NOTE_FP})
        if "user-agent" not in expected and "user-agent" in values:
            assert values.pop("user-agent").startswith("Python/")
        transport = {"host", "accept", "accept-encoding", "content-length", "connection", "cookie", "ds"}
        assert {k: v for k, v in values.items() if k not in transport} == expected

    def native(self, method, url, headers, key, calls, *, params=None, body=None):
        location = urlsplit(str(url))
        assert key == self.key and method == "GET" and body is None
        assert location.hostname == self.host and location.path == self.role_path and not location.query
        assert params == self.query and all(type(params[k]) is type(v) for k, v in self.query.items())
        self.headers(headers)
        calls.append(dict(overseas=self.overseas, path=self.role_path, query=params,
                          checked_application=True, sequence=self.reads + 1))
        return self.response()

    def player_policy(self, owner):
        from ygl_test_subject.services.player_delivery import PlayerApplicationHeaders, PlayerDelivery
        from ygl_test_subject.services.player_source import PlayerQueryField, PlayerReadPolicy, PlayerRoleQuery

        application = PlayerApplicationHeaders(
            tuple(self.constants.items()), issuer_device=self.device and not self.request_id,
            request_id_header="x-rpc-device_id" if self.request_id else None,
        )
        fields = tuple(PlayerQueryField(k, (v,)) for k, v in self.role_arguments)
        return PlayerReadPolicy(
            owner, self.source, self.host, self.role_path, "account",
            PlayerRoleQuery(*(self.role_keys or ("uid", "region")), (self.region,), fields),
            PlayerDelivery(None, cookie_names=("account_id", "cookie_token"),
                           proof_header="DS", role_headers=application,
                           forward_role=self.forward_role, forward_proof=self.forward_proof),
        )

    def test_plugin(self, generation):
        if not self.seeding:
            root = generation / "source"
            assert (root / self.package / self.package / "__init__.py").is_file()
            return root
        folder = generation / "fixture" / self.package
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SEED, folder / "__init__.py")
        shutil.copyfile(Path(__file__).with_name("fixture_role_ids.py"), folder / "fixture_role_ids.py")
        return folder.parent

    def configure_app(self, app, peer):
        from aiohttp import web

        @web.middleware
        async def inspect(request, handler):
            if request.path == self.role_path:
                self.headers(request.headers)
            return await handler(request)

        app.middlewares.append(inspect)

    def confirm(self, peer, session_id):
        self.peer = peer
        peer.role_arguments = self.role_arguments
        peer.device_for_account = lambda _: {"id": NOTE_DEVICE, "fp": NOTE_FP}
        role = self.test_uid[:-1] + str((int(self.test_uid[-1]) + 1) % 10) if self.wrong_role else self.test_uid
        cookie = f"account_id={self.account};cookie_token={self.token}"
        return peer.confirm(session_id, self.account, cookie.encode(), role=role, region=self.region)

    def resource_body(self, path):
        assert path == self.role_path
        return self.response()

    async def check_restart(self, command, enable, login, binding, digest):
        async def compare(name, who="alice"):
            before = self.delivery_count
            result = await command(self.command, who)
            if not self.texts[name]:
                # Core hides the handled result for a private command.
                assert result is None and self.route.status.value == "no_output"
                assert self.route.receipt is None and self.delivery_count == before
                return
            assert self.delivered_text(result, before) == self.texts[name], name

        seed = await command(self.seed)
        if hasattr(seed, "command_reply"):
            assert private_text(seed) == "synthetic record inserted"
        else:
            assert document_lines(seed.document) == ["synthetic record inserted"]
        await enable(False)
        self.seeding = False
        await enable(True)
        assert (await command(self.bind)).status.value == "success"
        denied = await command(self.command)
        assert denied.status.value == "error" and not self.peer.receipts
        assert (await command("fixture-revoke")).status.value == "success"
        self.wrong_role = False
        await login()
        for index, name in enumerate(OWNER_CASES, 1):
            await compare(name)
            assert self.reads == index
            assert [r[0] for r in self.peer.receipts] == ["material", "resource"] * index
        assert len(self.identifiers) == (len(OWNER_CASES) if self.request_id else 0)
        await compare("other", "bob")
        assert len(self.peer.receipts) == 2 * len(OWNER_CASES)
        assert (await command("fixture-revoke")).status.value == "success"
        assert (await command(self.command)).status.value == "error"
        assert self.reads == len(OWNER_CASES) and len(self.peer.receipts) == 2 * self.reads
        return dict(package=digest, worker=binding[2], snapshot=binding[4], profile=self.key,
                    overseas=self.overseas, resource=self.role_path, owner_reads=self.reads,
                    fresh_request_ids=len(self.identifiers), matched=True, rendered_exact=True,
                    refusal=REFUSAL, recovered=True,
                    other_disposition="sent" if self.texts["other"] else "no_output",
                    wrong_role_reads=0, other_reads=0, revoked_reads=0)


def native_main():
    from contracts.accounts import upstream_account_contract as contract

    def scenarios(key, stored):
        runpy.run_path(str(SEED))
        case = Ledger(key, not stored)
        session.reply = case.native
        session.handler_trace = partial(session.handler_trace, extra=("send_monthly_data",))
        return [
            ("bind", "A", case.bind), ("seed", "A", case.seed),
            *((name, "A", case.command) for name in OWNER_CASES),
            ("other", "B", case.command),
        ]

    session.scenarios = scenarios
    contract.__file__ = __file__
    contract.main()


def main():
    if "--mode" in sys.argv:
        return native_main()
    parser = argparse.ArgumentParser(description=__doc__)
    add_core_archive_options(parser)
    for name in ("core", "package", "native", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--core-commit", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=GAMES, required=True)
    parser.add_argument("--current", action="store_true", help="Require the current pinned native receipt")
    args = parser.parse_args()
    raw = args.native.read_bytes()
    cases = verified_cases(raw, args.profile) if args.current else json.loads(raw)["cases"]
    rows = {r["case"]: r for r in cases}
    case = Ledger(args.profile, rows["first"]["http_details"][0]["overseas"])
    if args.current:
        case.native_reference = COMMIT
    case.texts = {}
    for index, name in enumerate((*OWNER_CASES, "other"), 1):
        row = rows[name]
        assert not row["external_http"]
        assert row["executed_handlers"] == [
            f"plugins.{case.package}.{case.package}.{case.package.lower()}_note.send_monthly_data"
        ]
        if name != "other":
            (request,) = row["http_details"]
            assert request["checked_application"] and request["sequence"] == index
            assert request["path"] == case.role_path and request["query"] == case.query
        else:
            assert not row["http_details"]
        if name == "other" and case.key == "genshin":
            assert row["parts"] == []
            case.texts[name] = ""
        else:
            (part,) = row["parts"]
            assert part["text"]
            case.texts[name] = part["text"]
    assert "102" in case.texts["first"] and "103" in case.texts["repeat"]
    assert str(REFUSAL) in case.texts["refused"] and "105" in case.texts["recovered"]
    assert case.texts["first"] != case.texts["repeat"]
    args.source = case.source
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        report = asyncio.run(check(args, Path(folder), case))
    report.update(native_sha256=sha256(raw).hexdigest(), core=args.core_commit,
                  core_archive=args.core_archive_sha256)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
