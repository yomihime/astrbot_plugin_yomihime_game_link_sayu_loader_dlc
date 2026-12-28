"""Pinned role-card oracle. Only replace the final native aiohttp transport."""

import argparse
import asyncio
from hashlib import md5, sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid3

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import COMMIT as REFERENCE_COMMIT, copy_reference
from contracts.support.native_contract import offline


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


def application_constants(overseas):
    static = {"x-rpc-client_type": "5"}
    if overseas:
        static.update({
            "x-rpc-app_version": "1.5.0", "x-rpc-language": "zh-cn",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/111.0.5563.116 Safari/537.36",
        })
    else:
        static.update({
            "x-rpc-app_version": "2.102.1", "X-Requested-With": "com.mihoyo.hyperion",
            "Referer": "https://webstatic.mihoyo.com/", "Origin": "https://webstatic.mihoyo.com/",
            "User-Agent": "Mozilla/5.0 (Linux; Android 13; PHK110 Build/SKQ1.221119.001; wv) "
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
        "role_fixture", Path(__file__).resolve().parents[3] / "tests/player_fixture/role_card_plugin.py"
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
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
        subprocess.run([sys.executable, "-IB", "-X", "utf8", str(Path(__file__).resolve()),
                        "--child", "--reference", str(args.reference.resolve()), "--output", str(observed)],
                       cwd=work, env=env, timeout=90, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True)
        evidence = json.loads(observed.read_bytes())
        evidence["oracle_script_sha256"] = sha256(Path(__file__).read_bytes()).hexdigest()
        args.output.write_text(json.dumps(evidence, indent=2), encoding="utf8")
        if "error" in evidence:
            raise RuntimeError(evidence["stack"])


if __name__ == "__main__":
    main()
