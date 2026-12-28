"""Check native and packaged role cards against the same callers, payloads and device registry."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import traceback
from dataclasses import dataclass
from hashlib import md5, sha256
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid3

from contracts.cli import current_command, observe_child
from contracts.delivery.player_delivery_contract import (
    ROOT, add_paired_options, check as check_player, observe_read_reuse,
)
from contracts.mys.player import install_probe
from contracts.support.host_fixture import private_text
from contracts.support.native_contract import offline
from contracts.support.reference import COMMIT as REFERENCE_COMMIT, copy_reference

PLUGIN = ROOT / "tests/player_fixture/role_card_plugin.py"
DEFAULT_GAME = "direct_default_game"
ENROLLED_GAME = "direct_enrolled_game"


def enrolled_device(account):
    return {"id": f"00000000-0000-4000-8000-{account.zfill(12)}", "fp": account.zfill(13)}


def account_test_device(account):
    """Controlled issuer's registry, limited to these fixed synthetic identities."""
    if account not in {str(700000000 + index) for index in range(len(role_cases()) + 1)}:
        raise ValueError("account is outside the synthetic issuer fixture")
    device = str(uuid3(NAMESPACE_URL, account))
    return {"id": device, "fp": md5(device.encode(), usedforsecurity=False).hexdigest()[:13]}


def application_constants(overseas, *, current=True):
    static = {"x-rpc-client_type": "5"}
    if overseas:
        static.update({
            "x-rpc-app_version": "1.5.0", "x-rpc-language": "zh-cn",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/111.0.5563.116 Safari/537.36",
        })
    else:
        # The 0.12.2 WebView header joins the two tokens without a space.
        separator = " " if current else ""
        static.update({
            "x-rpc-app_version": "2.102.1", "X-Requested-With": "com.mihoyo.hyperion",
            "Referer": "https://webstatic.mihoyo.com/", "Origin": "https://webstatic.mihoyo.com/",
            "User-Agent": f"Mozilla/5.0 (Linux; Android 13; PHK110 Build/SKQ1.221119.001; wv){separator}"
                          "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/"
                          "126.0.6478.133 Mobile Safari/537.36 miHoYoBBS/2.102.1",
        })
    return static


def header_observation(headers, overseas, device_id, fp, account):
    """Export names and predicate results only, including unexpected transport headers."""
    actual = {key.lower(): value for key, value in headers.items()}
    static = {key.lower(): value for key, value in application_constants(overseas).items()}
    device = {"x-rpc-device_id": device_id, "x-rpc-device_fp": fp}
    account_device = account_test_device(account)
    return {
        "present": sorted(actual),
        "native_static_matches": {key: actual.get(key) == value for key, value in static.items()},
        "stored_test_device_matches": {key: actual.get(key) == value for key, value in device.items()},
        "issuer_account_device_matches": {
            f"x-rpc-device_{k}": actual.get(f"x-rpc-device_{k}") == value for k, value in account_device.items()
        },
    }


def device_boundary_case():
    envelope = {"retcode": 0, "data": {"list": [{"game_id": 2}]}}
    return DEFAULT_GAME, False, envelope, envelope


def role_cases():
    roles = [{"game_id": 2, "game_role_id": "600000071"}, {"game_id": 6, "label": "fixture"}]
    envelope = {"retcode": 0, "data": {"list": roles}, "message": "fixture"}
    return [
        ("cn", False, {"retcode": 0, "data": {"list": roles}}, roles),
        ("os", True, {"retcode": 0, "data": {"list": []}}, []),
        ("stored", True, {"data": {"list": roles}}, roles),
        ("error", True, {"retcode": -777, "data": None}, -777),
        ("alternate_error", False, {"code": -778}, -778),
        ("missing_data", True, {"retcode": 0}, "KeyError"),
        ("missing_list", True, {"data": {}}, "KeyError"),
        ("null_data", True, {"data": None}, "TypeError"),
        ("direct_explicit", False, envelope, envelope),
        ("direct_header", True, envelope, envelope),
        ("direct_precedence", False, envelope, envelope),
        ("direct_error", True, {"retcode": -779}, -779),
        ("subclass", True, envelope, roles),
        (ENROLLED_GAME, False, envelope, envelope),
        ("argument_keys", False, envelope, roles),
    ]


async def check():
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    import aiohttp
    from gsuid_core.utils.database import base_models
    await base_models.init_database()
    from gsuid_core.utils.database.startup import create_core_tables
    from gsuid_core.utils.database.models import GsUser
    from gsuid_core.utils.api.mys import MysApi
    from gsuid_core.utils.api.mys.request import MysApi as PublicClass
    from gsuid_core.utils.api.mys_api import mys_api

    assert MysApi is PublicClass and isinstance(mys_api, MysApi)
    spec = spec_from_file_location(
        "role_fixture", PLUGIN
    )
    plugin = module_from_spec(spec)
    spec.loader.exec_module(plugin)
    await create_core_tables()
    rows = []
    calls = []

    class Response:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def json(self):
            return payload

    async def service(self, method, url, **kwargs):
        location = urlsplit(str(url))
        headers = kwargs["headers"]
        assert location.path == "/game_record/card/wapi/getGameRecordCard"
        assert method == "GET" and kwargs["params"] == {"uid": account}
        assert headers.get("Cookie") == credential and headers.get("DS")
        device = enrolled_device(account) if name == ENROLLED_GAME else {
            "id": plugin.DEVICE_ID, "fp": plugin.DEVICE_FP,
        }
        exposure = header_observation(headers, overseas, device["id"], device["fp"], account)
        assert all(exposure["native_static_matches"].values())
        if name in (DEFAULT_GAME, ENROLLED_GAME):
            assert all(exposure["stored_test_device_matches"].values())
        else:
            assert headers.get("x-rpc-device_id") == mys_api.get_overseas_device_id(account)
            assert headers.get("x-rpc-device_fp") == mys_api.get_overseas_device_fp(account)
            assert all(exposure["issuer_account_device_matches"].values())
        calls.append({"host": location.hostname, "credential_matched": True, "signed": True,
                      "headers": exposure})
        return Response()

    with patch.object(aiohttp.ClientSession, "_request", service):
        for index, (name, overseas, payload, expected) in enumerate([*role_cases(), device_boundary_case()]):
            account = str(700000000 + index)
            credential = "account_id=" + account + ";cookie_token=local-test-input"
            if name in ("stored", "argument_keys"):
                await GsUser.insert_data(user_id="reader", bot_id="test", uid=account,
                                         mys_id=account, cookie=credential)
            if name in (DEFAULT_GAME, ENROLLED_GAME):
                await plugin.seed_game_device("reader", "test", account, credential, name == ENROLLED_GAME)
            supplied = None if name == "stored" else credential
            before = len(calls)
            try:
                result = await plugin.role_query(account, overseas, name, supplied)
            except (KeyError, TypeError) as exc:
                result = type(exc).__name__
            count = len(calls) - before
            assert count == (3 if name == "argument_keys" else 1) and result == expected, name
            assert all(call == calls[-1] for call in calls[before:])
            assert calls[-1]["host"] == (
                "bbs-api-os.hoyolab.com" if overseas else "api-takumi-record.mihoyo.com"
            )
            rows.append({"case": name, "result": result, "requests": count, **calls[-1]})
    await base_models.engine.dispose()
    fixture = Path(spec.origin)
    return {"reference": REFERENCE_COMMIT, "calls": rows[:-1], "device_boundary": rows[-1],
            "fixture_sha256": sha256(fixture.read_bytes()).hexdigest()}


def run_case(parser):
    parser.paths("reference", "output")
    parser.add_argument("--child", action="store_true")
    args = parser.parse_args()
    if args.child:
        try:
            report = asyncio.run(check())
        except Exception as exc:
            report = {"error": type(exc).__name__, "stack": [
                [Path(frame.filename).name, frame.name, frame.lineno]
                for frame in traceback.extract_tb(exc.__traceback__)[-8:]
            ]}
        args.output.write_text(json.dumps(report, indent=2), encoding="utf8")
        return
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        copy_reference(args.reference.resolve(), work)
        observed = work / "observed.json"
        env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "PATH"}}
        for key in ("TMP", "TEMP", "USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA"):
            env[key] = folder
        # Native DEBUG logs include headers. Only export the checked, redacted report.
        subprocess.run([sys.executable, *current_command(),
                        "--child", "--reference", str(args.reference.resolve()), "--output", str(observed)],
                       cwd=work, env=env, timeout=90, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True)
        evidence = json.loads(observed.read_bytes())
        evidence["oracle_script_sha256"] = sha256(Path(__file__).read_bytes()).hexdigest()
        args.output.write_text(json.dumps(evidence, indent=2), encoding="utf8")
        if "error" in evidence:
            raise RuntimeError(evidence["stack"])


@dataclass
class Scenario:
    name: str
    overseas: bool
    payload: dict
    expected: object
    account: str
    native_headers: dict
    policy: str
    native_requests: int
    token: str = "local-test-input"

    def delivery_options(self):
        if self.policy == "baseline":
            return {}
        from ygl_test_subject.services.player_delivery import PlayerApplicationHeaders

        return {"account_headers": PlayerApplicationHeaders(
            constants=tuple(application_constants(self.overseas).items()), issuer_device=True
        )}

    def watch_peer(self, stack, core):
        from tests.fixtures import player_delivery

        assert Path(player_delivery.__file__).resolve().is_relative_to(core.resolve())
        self.core_files = {
            path: sha256((core / path).read_bytes()).hexdigest() for path in (
                "services/player_delivery.py", "services/player_source.py",
                "services/module_services.py", "tests/fixtures/player_delivery.py",
            )
        }
        self.reuse = observe_read_reuse(stack)
        self.arrivals = []
        self.resource_headers = []
        peer_type = player_delivery.PlayerPeer

        def watch(stage, original):
            async def observed(peer, request):
                self.arrivals.append(stage)
                if stage == "resource":
                    device = enrolled_device(self.account) if self.name == ENROLLED_GAME else {
                        "id": "fixture-existing-device", "fp": "fixture-existing-fp",
                    }
                    self.resource_headers.append(header_observation(
                        request.headers, self.overseas, device["id"], device["fp"], self.account
                    ))
                return await original(peer, request)
            return observed

        for stage in ("login", "issue", "resource"):
            stack.enter_context(patch.object(peer_type, stage, watch(stage, getattr(peer_type, stage))))

    def test_plugin(self, root):
        # The frozen PYZ gets a separate test plugin in its normal source argument.
        source = root / "fixture-source"
        package = source / "GenshinUID"
        return str(install_probe(PLUGIN, package))

    async def observe(self, command, peer, binding, digest):
        zone = "os" if self.overseas else "cn"
        if self.policy == "account-application":
            def issue_test_device(subject):
                assert subject == self.account
                return enrolled_device(subject) if self.name == ENROLLED_GAME else account_test_device(subject)
            peer.device_for_account = issue_test_device
        before = len(peer.receipts)
        assert self.arrivals == ["login"] and not self.resource_headers
        if self.name in (DEFAULT_GAME, ENROLLED_GAME):
            mode = "seed_enrolled" if self.name == ENROLLED_GAME else "seed_device"
            seed = await command(f"rolefixture {self.account} {zone} {mode}")
            if hasattr(seed, "command_reply"):
                assert private_text(seed) == "role fixture confirmed stored device"
            else:
                assert seed.status.value == "success" and any(
                    block.kind == "text" and "role fixture confirmed stored device" in block.text
                    for block in seed.document.ordered_blocks
                )
        result = await command(f"rolefixture {self.account} {zone} {self.name}")
        if self.name == DEFAULT_GAME or self.name == ENROLLED_GAME and self.policy == "baseline":
            code = result.error.code.value if result.error else None
            if (result.status.value, code) != ("error", "unsupported"):
                # Frozen negative controls can return a business code. Expose only
                # whether it was the known -51, never the payload or error text.
                if getattr(result, "command_reply", None) is not None:
                    minus_51 = any(
                        part.kind == "text" and "role-result=-51" in part.data
                        for frame in result.command_reply.frames for part in frame
                    )
                else:
                    blocks = getattr(result.document, "ordered_blocks", ())
                    minus_51 = any(b.kind == "text" and "role-result=-51" in b.text for b in blocks)
                raise AssertionError((self.name, result.status.value, code, minus_51, self.arrivals))
            assert self.arrivals == ["login"] and not self.resource_headers
            assert len(peer.receipts) == before
            return dict(case=self.name, result="unsupported", territory=zone, resource_requests=0,
                        after_login_tls_arrivals=[], native_headers=self.native_headers,
                        stored_device_verified=True, native_equivalent=False, worker=binding[2], package=digest)
        assert result.status.value == "success", (self.name, result.status.value)
        if hasattr(result, "command_reply"):
            raw = private_text(result)
            assert raw.startswith("role-result=")
        else:
            blocks = result.document.ordered_blocks
            texts = [block.text for block in blocks if block.kind == "text"]
            raw, = [value for value in texts if "role-result=" in value]
        value = json.loads(raw.split("role-result=", 1)[1])
        assert value == self.expected
        path = "/game_record/card/wapi/getGameRecordCard"
        expected_query = (("uid", self.account),)
        requests = peer.receipts[before:]
        assert requests == [
            ("material", path, expected_query), ("resource", path, expected_query)
        ] * self.native_requests, (self.name, requests)
        assert self.arrivals == ["login"] + ["issue", "resource"] * self.native_requests
        repeated = self.name in {"cn", "os", "stored", "error", "alternate_error", "subclass", "argument_keys"}
        assert self.reuse == ([True] * self.native_requests if repeated else []), (self.name, self.reuse)
        headers = self.resource_headers[0]
        assert self.resource_headers == [headers] * self.native_requests
        received, native = set(headers["present"]), set(self.native_headers["present"])
        assert {"ds", "cookie"} <= received
        extra = received - native
        assert extra <= {"accept", "accept-encoding", "host", "connection"}
        if self.policy == "account-application":
            assert not native - received
            device_check = (
                "stored_test_device_matches" if self.name == ENROLLED_GAME else "issuer_account_device_matches"
            )
            for field in ("native_static_matches", device_check):
                assert all(self.native_headers[field].values())
                assert headers[field] == self.native_headers[field]
            assert len(peer.application_receipts) == self.native_requests
        else:
            assert not any(headers["native_static_matches"].values())
            assert not any(headers["issuer_account_device_matches"].values())
            assert "x-rpc-device_id" not in received and "x-rpc-device_fp" not in received
        return dict(case=self.name, result=value, territory=zone, resource_requests=self.native_requests,
                    reuse_checks=len(self.reuse), credential_and_proof_verified=True, worker=binding[2], package=digest,
                    native_headers=self.native_headers, tls_received_headers=headers,
                    only_native_header_names=sorted(native-received), only_tls_header_names=sorted(received-native))


def run_role_card_loader(parser):
    parser.paths("core", "package")
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--native", type=Path, required=True, help="native package session receipt")
    parser.add_argument("--oracle", type=Path, required=True, help="native role-card receipt")
    parser.paths("output")
    parser.add_argument("--case", type=int)
    parser.add_argument("--policy", choices=("baseline", "account-application"), default="account-application")
    add_paired_options(parser)
    parser.set_defaults(current=True)
    args = parser.parse_args()
    cases = [*role_cases(), device_boundary_case()]
    oracle = json.loads(args.oracle.read_bytes())
    assert oracle["reference"] == REFERENCE_COMMIT
    assert oracle["oracle_script_sha256"] == sha256(
        Path(__file__).read_bytes()
    ).hexdigest()
    assert oracle["fixture_sha256"] == sha256(
        PLUGIN.read_bytes()
    ).hexdigest()
    if args.case is not None:
        expected = [*oracle["calls"], oracle["device_boundary"]][args.case]
        scenario = Scenario(*cases[args.case], str(700000000 + args.case), expected["headers"],
                            args.policy, expected["requests"])
        assert expected["case"] == scenario.name and expected["result"] == scenario.expected
        args.source = "sayu_player_os" if scenario.overseas else "sayu_player_cn"
        args.profile = "genshin"
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            result = asyncio.run(check_player(args, Path(folder), scenario))
        result["host_policy"] = args.policy
        result["core_files_sha256"] = scenario.core_files
        args.output.write_text(json.dumps(result), encoding="utf8")
        return
    results = []
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
        for index in range(len(cases)):
            out = Path(folder) / f"{index}.json"
            results.append(observe_child(
                sys.executable, *sys.argv[1:], "--case", str(index),
                output=out, cwd=None, timeout=180,
            ))
    args.output.write_text(json.dumps({"calls": results[:-1], "device_boundary": results[-1]}, indent=2),
                           encoding="utf8")
