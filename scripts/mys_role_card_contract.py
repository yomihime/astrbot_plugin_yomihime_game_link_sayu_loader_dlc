"""Pinned role-card oracle. Only replace the final native aiohttp transport."""

import argparse
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_contract import REFERENCE_COMMIT, copy_reference, offline


def role_cases():
    roles = [{"game_id": 2, "game_role_id": "600000071"}, {"game_id": 6, "label": "fixture"}]
    return [
        ("cn", False, {"retcode": 0, "data": {"list": roles}}, roles),
        ("os", True, {"retcode": 0, "data": {"list": []}}, []),
        ("stored", True, {"data": {"list": roles}}, roles),
        ("error", True, {"retcode": -777, "data": None}, -777),
        ("alternate_error", False, {"code": -778}, -778),
        ("missing_data", True, {"retcode": 0}, "KeyError"),
        ("missing_list", True, {"data": {}}, "KeyError"),
        ("null_data", True, {"data": None}, "TypeError"),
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
        calls.append({"host": location.hostname, "credential_matched": True, "signed": True})
        return Response()

    with patch.object(aiohttp.ClientSession, "_request", service):
        for index, (name, overseas, payload, expected) in enumerate(role_cases()):
            account = str(700000000 + index)
            credential = "account_id=" + account + ";cookie_token=local-test-input"
            if name == "stored":
                await GsUser.insert_data(user_id="reader", bot_id="test", uid=account,
                                         mys_id=account, cookie=credential)
            supplied = None if name == "stored" else credential
            before = len(calls)
            try:
                result = await mys_api.get_mihoyo_bbs_info(account, supplied, overseas)
            except (KeyError, TypeError) as exc:
                result = type(exc).__name__
            assert len(calls) == before + 1 and result == expected, name
            assert calls[-1]["host"] == (
                "bbs-api-os.hoyolab.com" if overseas else "api-takumi-record.mihoyo.com"
            )
            rows.append({"case": name, "result": result, **calls[-1]})
    await base_models.engine.dispose()
    return {"reference": REFERENCE_COMMIT, "calls": rows}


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
