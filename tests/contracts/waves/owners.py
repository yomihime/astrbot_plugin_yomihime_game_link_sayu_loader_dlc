"""Offline Waves callbacks and separate processes for each persistence phase."""

import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
from unittest.mock import patch

from contracts.accounts import upstream_account_contract as contract
from contracts.cli import current_command

OWNERS = (("A", "onebot"), ("B", "onebot"), ("A", "other"))


def offline_startup(stack):
    import httpx
    import httpx2

    for client in (httpx, httpx2):

        def respond(self, request, library=client):
            return library.Response(503, request=request)

        async def respond_async(self, request, respond=respond):
            return respond(self, request)

        stack.enter_context(
            patch.object(client.HTTPTransport, "handle_request", respond)
        )
        stack.enter_context(
            patch.object(
                client.AsyncHTTPTransport, "handle_async_request", respond_async
            )
        )


def offline_backend(key, mode, work, libraries, stack, lifecycle):
    if key != "waves":
        raise ValueError("this fixture uses the fixed Waves package")
    if mode == "loader":
        lifecycle["resource_broker"] = contract.install_loader_io(stack, work)
    else:
        runpy.run_path(str(contract.ROOT / "worker/worker_storage.py"))[
            "install_write_guard"
        ](work, work / "data")
    sys.addaudithook(contract.offline)
    offline_startup(stack)
    if mode == "loader":
        return contract.loader(work, key, lifecycle)
    return contract.native(work, contract.LOCK[key]["package"], libraries, lifecycle)


def generations(phase_env, count):
    path = Path(sys.argv[sys.argv.index("--output") + 1])
    phases = []
    for phase in range(1, count + 1):
        intermediate = path.with_name(f"{path.stem}-{phase}.json")
        args = sys.argv[1:].copy()
        args[args.index("--output") + 1] = str(intermediate)
        ret = subprocess.run(
            [sys.executable, *current_command(), *args],
            env={**os.environ, phase_env: str(phase)},
        )
        phases.append(
            json.loads(intermediate.read_bytes())
            if intermediate.exists()
            else {"exit": ret.returncode}
        )
        path.write_text(
            json.dumps({"phases": phases}, ensure_ascii=False), encoding="utf8"
        )
        if ret.returncode:
            raise SystemExit(ret.returncode)


def read_pair(parser, arguments):
    parser.add_argument("native", type=Path)
    parser.add_argument("loader", type=Path)
    args = parser.parse_args(arguments)
    return json.loads(args.native.read_bytes()), json.loads(args.loader.read_bytes())


def owner_case(parser, child, compare, *, phase=None, count=1):
    if sys.argv[1:2] == ["compare"]:
        compare(*read_pair(parser, sys.argv[2:]))
    elif phase and "--child" in sys.argv and phase not in os.environ:
        generations(phase, count)
    else:
        contract.run_case(parser, operation=child)
