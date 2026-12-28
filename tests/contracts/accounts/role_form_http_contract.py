"""Exercise the private form port through a packaged worker and a bound SDK client."""

import argparse
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402


async def exercise(worker, sdk):
    sys.addaudithook(offline)
    sys.path[:0] = [str(worker), str(sdk), str(ROOT / "packages")]
    import aiohttp
    import yomihime_game_link_sdk as api
    from player_form_client import form_client
    from player_http import MissingPlayerAuthority, player_scope
    from player_sources import FORM_AGENT, FORM_TYPE
    from plugin_bindings import binding_scope
    from port_errors import Unsupported

    sys.modules["sayu_loader._api_v2"] = api
    from sayu_loader.sayu.player_http import PlayerReads

    host = "https://api.kurobbs.com"
    path = "/gamer/role/list"
    actor, adapter = "owner", "fixture"
    token, device = "fixture-session-only", "d" * 32
    headers = {"token": token, "devCode": device, "Content-Type": FORM_TYPE,
               "User-Agent": FORM_AGENT, "source": "ios"}
    digest = sha256(json.dumps(["player-form-v1", token, device], separators=(",", ":")).encode()).hexdigest()
    mime = "application/json; charset=utf-8"
    choices = []

    class Service:
        async def fetch_player(self, request, *, expected):
            assert request == api.HttpRequest("sayu_waves_roles", path, "POST")
            assert expected == api.PlayerReadExpectation(None, digest, form_choice=expected.form_choice)
            choices.append(expected.form_choice)
            body = b'{"code":200,"data":[]}' if expected.form_choice == "3" else b"invalid"
            return api.HttpResponse(200, {"Content-Type": mime}, body, host + path)

    nonce = os.urandom(16).hex()
    bridge = PlayerReads("sayuww", nonce, Service())
    read, write = os.pipe()
    pending = []
    with os.fdopen(read, "rb") as src, os.fdopen(write, "wb", buffering=0) as dst:
        async def respond(frame):
            try:
                reply = await bridge.reply(frame)
                dst.write(json.dumps(reply).encode("ascii") + b"\n")
            except BaseException:
                dst.close()
                raise

        def send(frame):
            pending.append(asyncio.create_task(respond(frame)))

        original = aiohttp.ClientSession._request
        with (
            patch.object(sys, "stdin", SimpleNamespace(buffer=src)),
            form_client(),
            player_scope("sayuww", nonce, send, actor, adapter),
        ):
            async with aiohttp.ClientSession() as client:
                def post(game):
                    return client.post(host + path, headers=headers, data={"gameId": game},
                                       timeout=aiohttp.ClientTimeout(total=10))

                for user, game, failure in (("other", 3, Unsupported), (actor, 7, MissingPlayerAuthority)):
                    with binding_scope(user, adapter, True, account_records=True):
                        try:
                            await post(game)
                        except Unsupported as exc:
                            assert type(exc) is failure
                            continue
                        raise AssertionError("invalid form reached the issuer")
                assert not pending
                with binding_scope(actor, adapter, True, account_records=True):
                    async with post(3) as response:
                        assert type(response) is aiohttp.ClientResponse
                        assert response.status == 200 and response.method == "POST"
                        assert str(response.url) == host + path and response.headers["Content-Type"] == mime
                        assert await response.json() == {"code": 200, "data": []}
                        assert (await response.text()).encode() == await response.read()
                    assert response.closed
                    async with post("2") as response:
                        try:
                            await response.json()
                        except json.JSONDecodeError:
                            assert await response.read() == b"invalid"
                        else:
                            raise AssertionError("invalid JSON decoded")
                    async with post("3") as response:
                        assert b"".join([part async for part in response.content.iter_chunked(4)]) == (
                            b'{"code":200,"data":[]}'
                        )
                await asyncio.gather(*pending)
        assert aiohttp.ClientSession._request is original
    assert choices == ["3", "2", "3"]
    return {"aiohttp": aiohttp.__version__, "choices": choices, "denied": 2}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("worker", "sdk", "output"):
        parser.add_argument("--" + arg, type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    if sha256(args.worker.read_bytes()).hexdigest() != args.sha256:
        parser.error("worker hash mismatch")
    result = asyncio.run(exercise(args.worker.resolve(), args.sdk.resolve()))
    result.update(worker_sha256=args.sha256, sdk_sha256=sha256(args.sdk.read_bytes()).hexdigest())
    args.output.write_text(json.dumps(result), encoding="utf8")
