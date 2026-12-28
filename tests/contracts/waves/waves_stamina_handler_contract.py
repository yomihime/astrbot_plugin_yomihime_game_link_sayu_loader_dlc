"""Trace a pinned Waves daily-stamina chat with synthetic account and HTTP responses.

Use upstream_account_contract's --profile waves --mode native/loader interface.
The Loader side accepts --worker and --worker-sha256 and the packaged public IP
read fixture. No outbound connections or real game credentials are needed.
"""

from contextlib import asynccontextmanager
from hashlib import sha256
import json
import os
import subprocess
from pathlib import Path
import sys
import traceback
from collections import Counter
from types import SimpleNamespace
from urllib.parse import urlsplit
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.accounts import upstream_account_contract as contract
from contracts.waves.waves_binding_cleanup_contract import databases, snapshot


original_child = contract.child


async def child(key, mode, work, libraries, stack, lifecycle, *options):
    assert key == "waves"
    original_backend = getattr(contract, mode)
    observed = {"calls": [], "errors": [], "denial_sites": [], "daily_fixture_paths": [], "caught_persistence": []}
    role = contract.UID_A
    response_shape = os.environ.get("WAVES_STAMINA_RESPONSE", "success")
    assert response_shape in {"success", "omitted-message"}
    observed["response_shape"] = response_shape
    receiver = os.environ.get("WAVES_STAMINA_RECEIVER", "provided")
    assert receiver in {"provided", "unavailable", "legacy"}
    observed["receiver_fixture"] = receiver

    def trace(frame, event, arg):
        name = frame.f_code.co_name
        path = frame.f_code.co_filename.replace(chr(92), "/")
        if name not in {
            "send_daily_info_pic", "draw_stamina_img", "process_uid", "check_self_login",
            "select_waves_user", "get_daily_info", "get_base_info", "upsert_stamina_query",
            "_draw_stamina_img", "get_lang", "access", "_waves_request",
        }:
            return None
        if "XutheringWavesUID" not in path and not path.endswith("plugin_orm.py"):
            return None
        if event == "call" and name not in observed["calls"]:
            observed["calls"].append(name)
        if event == "line" and name == "process_uid" and frame.f_lineno == 143:
            observed["caught_persistence"].append(name)
        if event == "exception" and isinstance(arg[1], Exception) and not isinstance(arg[1], StopIteration):
            error = [name, type(arg[1]).__name__]
            if path.endswith("plugin_orm.py") and "active private owner task" in str(arg[1]):
                error.append("not the invocation's owner task")
            if isinstance(arg[1], FileNotFoundError) and arg[1].filename:
                error.append(Path(arg[1].filename).name)
            if error not in observed["errors"]:
                observed["errors"].append(error)
            if ((name in {"_waves_request", "check_self_login"} and type(arg[1]).__name__ in {"Unsupported", "NotImplementedError", "AttributeError", "TypeError"})
                    or (name in {"get_daily_info", "get_base_info"} and isinstance(arg[1], TypeError))
                    or (name == "_draw_stamina_img" and isinstance(arg[1], OSError))):
                observed["denial_sites"].append([
                    [Path(site.filename).name, site.name, site.lineno]
                    for site in traceback.extract_tb(arg[2])
                ])
        return trace

    @asynccontextmanager
    async def backend(*args, **kwargs):
        async with original_backend(*args, **kwargs) as (send, handlers):
            import aiohttp

            renderer = next(m for n, m in sys.modules.items() if n.endswith(".wutheringwaves_stamina.draw_waves_stamina"))
            original_request = aiohttp.ClientSession._request
            dispatching_daily = False

            async def origin(session, method, url, **opts):
                res = await original_request(session, method, url, **opts)
                dest = urlsplit(str(url))
                if (dest.hostname != "api.kurobbs.com" or method != "POST" or
                    res.payload.get("msg") != "fixture has no panel data"):
                    return res
                if dest.path == "/gamer/widget/game3/getData":
                    values = dict(name="fixture", img="", cur=47, total=200)
                    body = dict(gameId=3, userId=11, serverId="fixture", roleId=role,
                                roleName="Fixture", signInTxt="", hasSignIn=False,
                                energyData={**values, "refreshTimeStamp": 0},
                                livenessData=values, battlePassData=[])
                elif dest.path == "/aki/roleBox/akiBox/baseData":
                    body = {"id": int(role), "name": "Fixture", "level": 21}
                else:
                    return res
                if dispatching_daily:
                    observed["daily_fixture_paths"].append(dest.path)
                payload = {"code": 200, "data": body}
                if response_shape == "success":
                    payload["msg"] = "success"
                return type(res)(payload)

            async def dispatch(actor, text, n, adapter, **opts):
                nonlocal dispatching_daily
                if receiver == "provided":
                    opts["bot_self_id"] = "fixture"
                elif receiver == "unavailable" and mode == "native":
                    opts["bot_self_id"] = ""
                if text != "ww体力":
                    parts = await send(actor, text, n, adapter, **opts)
                else:
                    observed["before"] = snapshot(work)
                    dispatching_daily = True
                    sys.settrace(trace)
                    try:
                        parts = await send(actor, text, n, adapter, **opts)
                    finally:
                        sys.settrace(None)
                        dispatching_daily = False
                        observed["after"] = snapshot(work)
                dispatch.diagnostics = getattr(send, "diagnostics", [])
                dispatch.plugin_output = getattr(send, "plugin_output", None)
                return parts

            with (
                patch.object(aiohttp.ClientSession, "_request", origin),
                patch.object(renderer, "time", SimpleNamespace(time=lambda: 1735689600)),
            ):
                yield dispatch, handlers

    def cases(_):
        return [("bind", "A", "ww绑定" + role),
                ("synthetic_enrollment", "A", f"ww添加token {contract.SYNTHETIC},{contract.DEVICE}"),
                ("daily", "A", "ww体力")]

    with patch.object(contract, mode, backend), patch.object(contract, "scenarios", cases):
        result = await original_child(key, mode, work, libraries, stack, lifecycle, *options)
    case = result["cases"][-1]
    observed.update(
        endpoint_paths=[row[2] for row in case["external_http"]],
        request_fields=[{k: v for k, v in request.items() if k != "path"} for request in case["http_details"]],
        parts=case.get("parts"), error=case.get("error"),
        credential_state=result["cases"][-2]["state"]["credential_rows"],
    )
    observed["row_fields"] = []
    for _, db in databases(work):
        cursor = db.execute("SELECT * FROM WavesStaminaRecord ORDER BY id")
        names = [d[0] for d in cursor.description]
        for row in cursor:
            observed["row_fields"].append({
                k: sha256(json.dumps(v).encode()).hexdigest() for k, v in zip(names, row, strict=True)
            })
    assert "send_daily_info_pic" in observed["calls"] and not observed["before"]["rows"]
    assert observed["credential_state"] and all(r[2] for r in observed["credential_state"])
    if observed["after"]["rows"]:
        assert "upsert_stamina_query" in observed["calls"] and not observed["caught_persistence"]
        assert "/gamer/widget/game3/getData" in observed["daily_fixture_paths"]
        assert observed["after"]["rows"] == [["A", "onebot", role, 47]]
        observed["persistence_outcome"] = "original_handler_persisted_stamina"
    elif ["access", "Unsupported", "not the invocation's owner task"] in observed["errors"] and not observed["endpoint_paths"]:
        assert mode == "loader" and not observed["daily_fixture_paths"]
        assert observed["after"]["rows"] == []
        observed["persistence_outcome"] = "owner_task_denied_before_daily_source"
    else:
        assert mode == "loader"
        observed["persistence_outcome"] = "upstream_did_not_persist"
    return observed


def compare(native, loader):
    """Require equal account inputs and the same controlled request fields at every matched step."""
    assert native["commit"] == loader["commit"] and native["snapshot"] == loader["snapshot"]
    assert native["credential_state"] == loader["credential_state"]
    assert native["persistence_outcome"] == "original_handler_persisted_stamina"
    left, right = native["request_fields"], loader["request_fields"]
    assert native.get("response_shape") == loader.get("response_shape")
    receiver = native.get("receiver_fixture", "legacy")
    assert receiver == loader.get("receiver_fixture", "legacy")
    assert len(left) == len(native["endpoint_paths"]) and len(right) == len(loader["endpoint_paths"])
    assert not native["caught_persistence"]
    if loader["persistence_outcome"] == "original_handler_persisted_stamina":
        # Concurrent HTTP siblings may reach the transport in a different order.
        # No headers/form values, repeated requests or method/path pairs are omitted.
        assert Counter(json.dumps(r, sort_keys=True) for r in left) == Counter(
            json.dumps(r, sort_keys=True) for r in right
        )
        assert len(native["row_fields"]) == len(loader["row_fields"]) == 1
        a, b = native["row_fields"][0], loader["row_fields"][0]
        assert a.keys() == b.keys()
        projection = {k for k in a if a[k] != b[k]}
        assert projection == ({"bot_self_id"} if receiver == "legacy" else set())
        expected = {"provided": ("fixture", "fixture"), "unavailable": ("", ""),
                    "legacy": ("fixture", "")}[receiver]
        assert (a["bot_self_id"], b["bot_self_id"]) == tuple(
            sha256(json.dumps(value).encode()).hexdigest() for value in expected
        )
        assert not loader["caught_persistence"]
    elif any(any(site[1] == "refresh_bat_token" for site in stack) for stack in loader["denial_sites"]):
        assert native.get("response_shape") in (None, "omitted-message")
        assert loader["after"]["rows"] == []
        assert len(right) > len(left) and all(item in left for item in right)
    else:
        assert right == left[:len(right)] and len(right) < len(left)
        assert loader["after"]["rows"] == []
    return {
        "persistence": loader["persistence_outcome"],
        "controlled_requests": [len(left), len(right)],
        "all_fields_equal_in_order": left == right,
        "row_columns_different": sorted(projection) if loader["row_fields"] else [],
        "caught_upsert": loader["caught_persistence"],
    }


if __name__ == "__main__":
    if sys.argv[1:2] == ["compare"]:
        native, loader = [json.loads(Path(name).read_bytes()) for name in sys.argv[2:]]
        print(json.dumps(compare(native, loader)))
    else:
        choices = {"--omit-response-message": ("WAVES_STAMINA_RESPONSE", "omitted-message"),
                   "--without-receiver": ("WAVES_STAMINA_RECEIVER", "unavailable"),
                   "--legacy-host": ("WAVES_STAMINA_RECEIVER", "legacy")}
        flags = [flag for flag in choices if flag in sys.argv]
        if "--without-receiver" in flags and "--legacy-host" in flags:
            raise SystemExit("choose a single receiver fixture")
        for flag in flags:
            sys.argv.remove(flag)
            key, value = choices[flag]
            os.environ[key] = value
        launch = subprocess.run
        def keep_fixture_choice(args, *rest, **kwargs):
            if isinstance(args, list) and "--child" in args:
                args = [*args, *flags]
            return launch(args, *rest, **kwargs)
        contract.child = child
        contract.__file__ = __file__
        with patch.object(subprocess, "run", keep_fixture_choice):
            contract.main()
