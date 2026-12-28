"""Compare original public-data callbacks on pinned gsuid_core and a packaged DLC.

Use the locked reference interpreter for `native` and the supplied Core checkout's
environment for `core`. Optional --scripts identifies the delivery probe directory
when running this file from a separate verification checkout. Both modes accept
`--dataset matrix|rerun` and `--source-status 200|503`. Start each comparison
in a fresh profile to avoid the original response cache. Build online dataset
cases with --public-resources-only to send requests through the loopback peer.
With no dataset selected, the original MiniGG weapon and local fallback checks
run. All peers use ephemeral
certificates, synthetic public data and a server bound to loopback.
"""

import argparse
import asyncio
from contextlib import AsyncExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch
from zipfile import ZipFile

from contracts.cli import case_command, current_command
from contracts.delivery.catalog_contract_peer import CASES, HOST, LOCAL_COMMAND, peer
from contracts.support.runtime_fixture import private_env
from contracts.support.host_fixture import (
    check_command_frames, command_port, delivery_core, module_switch, single_route,
)

HERE = Path(__file__).resolve().parent


def received_parts(outcome, dataset, deliveries, event, kind):
    result = outcome.result
    if deliveries is None:
        if result.document is None:
            return []
        if dataset:
            return dataset.document_parts(result.document)
        return [
            dict(text=b.text) if b.kind == "text" else dict(kind=b.kind)
            for b in result.document.ordered_blocks
        ]
    if result.status.value != "success":
        # Core may deliver its own diagnostic, never a successful business frame.
        assert result.command_reply is None and result.document is None
        for target, message in deliveries:
            assert target == f"{event.platform}:{kind}:{event.conversation}"
            assert message.chain and all(isinstance(p, str) and p for p in message.chain)
        return []
    parts = check_command_frames(
        outcome, deliveries, event.conversation,
        adapter=event.platform, message_kind=kind,
        privacy="public" if kind == "GroupMessage" else "private",
    )
    if dataset is None:
        assert all(isinstance(part, str) for part in parts)
    return [dataset.image(p) if isinstance(p, bytes) else {"text": p} for p in parts]


async def check_core(args, work, dataset=None):
    sys.path.insert(0, str(args.core))
    import tests
    import yomihime_game_link_sdk as sdk
    from tests.host.test_astrbot_runtime import _Event
    from tests.services.test_admin_operations import _Renderer
    from ygl_test_subject.adapters.astrbot.runtime import (
        _AstrBotMessageIngress,
        _MessageReceipts,
    )

    assert Path(tests.__file__).resolve().is_relative_to(args.core)
    key = dataset.profile if dataset else "genshin"
    binding, route_name, extension, member_count = single_route(args, work, sdk, key, "catalog_module")
    if dataset:
        dataset.prepare(work / "profile/resources")
    owner = "sayu_loader/" + route_name
    (extension / "catalog_module.py").write_text(
        f"from sayu_loader.sayu.module import {key.title()}Factory as Factory\n",
        encoding="utf8",
    )
    spawn = asyncio.create_subprocess_exec

    async def guarded(exe, isolated, no_bytecode, archive, source, data, **kwargs):
        assert (isolated, no_bytecode) == ("-I", "-B")
        assert sha256(Path(archive).read_bytes()).hexdigest() == binding[2]
        assert Path(source).is_dir() and Path(source).parent == Path(archive).parent
        return await spawn(
            exe,
            *case_command("delivery", "player_delivery", directory=args.scripts.parent),
            "--worker-child",
            str(archive),
            str(source),
            str(data),
            **kwargs,
        )

    ingress = _AstrBotMessageIngress(object(), _MessageReceipts(), lambda *_: False)
    async with AsyncExitStack() as stack:
        stack.enter_context(patch.object(asyncio, "create_subprocess_exec", guarded))
        journal, _, _ = await stack.enter_async_context(
            dataset.peer(work) if dataset else peer(work)
        )
        context, port, cards = command_port(ingress, lambda: core.accepting)
        core = delivery_core(
            stack, work, ingress, owner,
            renderer=_Renderer(), message_port=port, command_card_renderer=cards,
        )
        await core.start()
        stack.push_async_callback(core.close, timeout=15)
        change = module_switch(core, "catalog-fixture", subject="catalog-fixture")
        await change(owner, True)
        rows = []
        if dataset and context is None:
            dataset.observe_cache(stack)
        for text in (
            dataset.commands
            if dataset
            else (
                *CASES,
                "gs查武器未收录测试甲1",
                "gs查武器天空之刃3",
                LOCAL_COMMAND,
            )
        ):
            route = (
                dataset.capability
                if dataset
                else ("query" if text == CASES[1] else "direct")
            )
            kind = "GroupMessage" if not dataset and route == "query" else "FriendMessage"
            event = _Event(
                kind, context=context,
                message="/ygl " + route_name + " " + route + " " + text,
            )
            event.sender = "catalog-public-fixture"
            event.conversation = (
                "catalog-public-group" if route == "query" else event.sender
            )
            start = len(journal)
            before = len(context.calls) if context is not None else 0
            outcome = await core.invoke_command(
                owner, route, {"text": text}, ingress=ingress.make(event)
            )
            result = outcome.result
            delivered = context.calls[before:] if context is not None else None
            blocks = received_parts(outcome, dataset, delivered, event, kind)
            rows.append(
                dict(
                    input=text,
                    capability=route,
                    status=result.status.value,
                    error=result.error.code.value if result.error else None,
                    parts=blocks,
                    wire=journal[start:],
                )
            )
    return dict(
        package=args.sha256,
        members_verified=member_count,
        worker=binding[2],
        snapshot=binding[4],
        cases=rows,
    )


async def run_native(args, work, dataset=None):
    from contracts.accounts.upstream_account_contract import LOCK, copy_reference, native
    from contracts.support.native_contract import REFERENCE_COMMIT

    spec = LOCK[dataset.profile if dataset else "genshin"]
    evidence = copy_reference(args.reference, work)
    archive = args.snapshot
    assert sha256(archive.read_bytes()).hexdigest() == spec["snapshot_sha256"]
    with ZipFile(archive) as z:
        z.extractall(work / "gsuid_core/plugins")
    libraries = args.libraries
    state = dict(phase="start", logged_errors=[], finished=[])
    if dataset:
        dataset.prepare(work / "data")
    async with dataset.peer(work) if dataset else peer(work) as (journal, port, cert):
        # Production httpx/anyio still constructs the request, Host, SNI and TLS handshake.
        # Only the test resolver and the final TCP address are local. All other connections are refused.
        from httpcore2._backends.auto import AutoBackend
        from httpcore._backends.auto import AutoBackend as HttpcoreBackend

        tcp = {b: b.connect_tcp for b in (AutoBackend, HttpcoreBackend)}

        async def dial(backend, host, port=None, **kwargs):
            if (host, port) != (dataset.host if dataset else HOST, 443):
                raise OSError("isolated test origin")
            return await tcp[type(backend)](
                backend, host="127.0.0.1", port=test_port, **kwargs
            )

        test_port = port

        def guard(event, args):
            if event == "socket.getaddrinfo" and args[0] not in (
                "127.0.0.1",
                b"127.0.0.1",
            ):
                raise PermissionError("isolated DNS")
            if event == "socket.connect" and args[1] != ("127.0.0.1", port):
                raise PermissionError("isolated network")
            if event in {
                "subprocess.Popen",
                "socket.bind",
                "socket.sendto",
                "os.system",
            }:
                raise PermissionError("isolated native fixture")

        sys.addaudithook(guard)
        with (
            patch.object(AutoBackend, "connect_tcp", dial),
            patch.object(HttpcoreBackend, "connect_tcp", dial),
            patch.dict(os.environ, {"SSL_CERT_FILE": str(cert)}),
        ):
            if dataset:
                from contracts.accounts import upstream_account_contract as capture

                capture.compact = dataset.native_capture(capture.compact)
            async with native(work, spec["package"], libraries, state) as (
                dispatch,
                handlers,
            ):
                assert any(
                    h.endswith(
                        dataset.handler
                        if dataset
                        else "genshinuid_wikitext.send_weapon"
                    )
                    for h in handlers
                )
                rows = []
                commands = dataset.commands if dataset else (*CASES, LOCAL_COMMAND)
                for i, text in enumerate(commands, 1):
                    start = len(journal)
                    parts = await dispatch("catalog-fixture", text, i, "local")
                    rows.append(dict(input=text, parts=parts, wire=journal[start:]))
                    if dataset:
                        dataset.check_wire(journal[start:])
                        continue
                    assert parts and bool(journal[start:]) == (text != LOCAL_COMMAND), (
                        "incomplete native callback"
                    )
    return dict(
        reference=REFERENCE_COMMIT,
        snapshot=spec["snapshot_sha256"],
        **evidence,
        cases=rows,
    )


def compare(record, native, args):
    from contracts.support.reference import verify_source

    verify_source(native, record["snapshot"], current=False)
    assert [row["input"] for row in native["cases"]] == [*CASES, LOCAL_COMMAND]
    first, second, _ = native["cases"]
    assert first["parts"] == [
        {"text": "天空之刃\n等级: 1（突破0）\n攻击力: 46\n元素充能效率: 12.0%"}
    ]
    assert second["parts"] == [
        {"text": "天空之刃\n等级: 2（突破0）\n攻击力: 54\n元素充能效率: 13.5%"}
    ]
    assert [len(first["wire"]), len(second["wire"])] == [2, 1]
    if args.baseline:
        assert all(
            row["status"] == "error" and not row["wire"] for row in record["cases"][:2]
        ), record
    else:
        for actual, expected in zip(record["cases"][:2], native["cases"][:2]):
            assert actual["status"] == "success" and all(
                actual[k] == expected[k] for k in ("input", "wire")
            ), actual
            assert "\n".join(p["text"] for p in actual["parts"]) == "\n".join(
                p["text"] for p in expected["parts"]
            )
        unknown, denied = record["cases"][2:4]
        assert (
            unknown["status"] == "error"
            and not unknown["wire"]
            and not unknown["parts"]
        )
        assert (
            denied["status"] == "error"
            and len(denied["wire"]) == 1
            and denied["wire"][0]["status"] == 503
            and not denied["parts"]
        )
    local, expected = record["cases"][-1], native["cases"][-1]
    assert (
        local["input"] == expected["input"] == LOCAL_COMMAND
        and local["status"] == "success"
        and not local["wire"]
    )
    assert "\n".join(p["text"] for p in local["parts"]) == "\n".join(
        p["text"] for p in expected["parts"]
    )


def arguments(parser):
    modes = parser.add_subparsers(dest="mode", required=True)
    native = modes.add_parser(
        "native", help="Run the upstream callbacks against the loopback source"
    )
    native.add_argument(
        "--reference",
        type=Path,
        required=True,
        help="Pinned gsuid_core checkout or verified source export",
    )
    native.add_argument(
        "--snapshot",
        type=Path,
        required=True,
        help="Locked original GenshinUID plugin ZIP",
    )
    native.add_argument(
        "--libraries",
        type=Path,
        required=True,
        help="Locked GenshinUID environment site-packages",
    )
    native.add_argument("--child-dir", type=Path, help=argparse.SUPPRESS)
    core = modes.add_parser(
        "core", help="Run packaged commands and compare to a native receipt"
    )
    core.add_argument(
        "--core",
        type=Path,
        required=True,
        help="Core checkout with its SDK and test ingress fixtures",
    )
    core.add_argument("--package", type=Path, required=True)
    core.add_argument("--sha256", required=True)
    core.add_argument("--native", type=Path, required=True)
    core.add_argument(
        "--baseline",
        action="store_true",
        help="Assert no source request and no weapon result on a package without the catalog source",
    )
    for mode in (native, core):
        mode.add_argument("--scripts", type=Path, default=HERE)
        mode.add_argument("--dataset", choices=("matrix", "rerun"))
        mode.add_argument(
            "--evidence-dir",
            type=Path,
            help="Optional crops from the synthetic resource documents",
        )
        mode.add_argument("--source-status", choices=(200, 503), type=int, default=200)
        mode.add_argument(
            "--work-root", type=Path, help="Optional parent for disposable directories"
        )
        mode.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    for key, value in vars(args).items():
        if isinstance(value, Path):
            setattr(args, key, value.resolve())
    return args


def run_case(parser):
    args = arguments(parser)
    # --scripts may point to the delivery fixtures in a separate checkout.
    sys.path.insert(0, str(args.scripts))
    from catalog_dataset_cases import DatasetCase

    dataset = (
        DatasetCase(args.dataset, args.source_status, args.evidence_dir)
        if args.dataset
        else None
    )
    if args.mode == "native" and args.child_dir:
        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        work = args.child_dir
        home = work / "home"
        home.mkdir()
        sys.dont_write_bytecode = True
        env = private_env(
            home, inherit=("PATH", "PROCESSOR_ARCHITECTURE", "PROCESSOR_ARCHITEW6432"),
        )
        os.environ.clear()
        os.environ.update(env, NO_PROXY="*")
        os.chdir(work)
        result = asyncio.run(run_native(args, work, dataset))
    else:
        with tempfile.TemporaryDirectory(
            dir=args.work_root, prefix="catalog-contract-"
        ) as tmp:
            if args.mode == "native":
                # Process exit closes gsuid_core's native logging handles on Windows
                # before the parent removes the source tree and TLS certificate.
                subprocess.run(
                    [
                        sys.executable,
                        *current_command(),
                        *sys.argv[1:],
                        "--child-dir",
                        tmp,
                    ],
                    check=True,
                )
                return
            result = asyncio.run(check_core(args, Path(tmp), dataset))
            original = json.loads(args.native.read_bytes())
            if dataset:
                dataset.compare(result, original)
            else:
                compare(result, original, args)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8"
    )
