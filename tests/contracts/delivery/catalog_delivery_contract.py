"""Compare original public-data callbacks on pinned gsuid_core and a packaged DLC.

Use the locked reference interpreter for `native` and the supplied Core checkout's
environment for `core`. Optional --scripts identifies the delivery probe directory
when running this file from a separate verification checkout. Both modes accept
`--dataset matrix|rerun` and `--source-status 200|503`. Start each comparison
in a fresh profile to avoid the original response cache. With no dataset selected,
the original MiniGG weapon and local fallback checks run. All peers use ephemeral
certificates, synthetic public data and a server bound to loopback.
"""

import argparse
import asyncio
from contextlib import AsyncExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

HERE = Path(__file__).resolve().parent
from contracts.delivery.catalog_contract_peer import CASES, HOST, LOCAL_COMMAND, peer  # noqa: E402


async def check_core(args, work, dataset=None):
    sys.path.insert(0, str(args.core))
    import tests
    import yomihime_game_link_sdk as sdk
    from tests.host.test_astrbot_runtime import _Event
    from tests.services.test_admin_operations import _MessagePort, _Renderer
    from ygl_test_subject.adapters.astrbot.runtime import (
        _AstrBotMessageIngress,
        _MessageReceipts,
    )
    from ygl_test_subject.core.contracts.administration import AdminOperation
    from ygl_test_subject.extensions.hot_update_protocol import (
        b05_manifest_bytes,
        parse_package_manifest,
        parse_release,
    )
    from ygl_test_subject.extensions.disk_manifest import parse_manifest
    from ygl_test_subject.infrastructure.http_transport import AioHttpTransport
    from ygl_test_subject.infrastructure.secret_codec import AESGCMSecretCodec
    from ygl_test_subject.services.core_runtime import CoreRuntime

    assert Path(tests.__file__).resolve().is_relative_to(args.core)
    assert sha256(args.package.read_bytes()).hexdigest() == args.sha256
    with ZipFile(args.package) as z:
        members = parse_release(z.read("release.json"))["files"]
        assert all(
            sha256(z.read(m["path"])).hexdigest() == m["sha256"] for m in members
        )
        manifest = json.loads(
            b05_manifest_bytes(
                parse_package_manifest(
                    z.read("packages/sayu_loader/yomihime.manifest.json"),
                    host_install=True,
                )
            )
        )
        z.extractall(work / "package")
    sys.path.insert(0, str(work / "package/packages"))
    sys.modules["sayu_loader._api_v2"] = sdk
    from sayu_loader.sayu import module as loader

    key = dataset.profile if dataset else "genshin"
    route_name = {"genshin": "sayugs", "waves": "sayuww"}[key]
    binding = loader.WORKERS[key]
    for filename, digest in (binding[1:3], binding[3:5]):
        assert sha256(Path(filename).read_bytes()).hexdigest() == digest
    loader.WORKERS[key] = (*binding[:-1], str(work / "profile"))
    if dataset:
        dataset.prepare(work / "profile/resources")
    owner = "sayu_loader/" + route_name
    extension = work / "extensions/sayu_loader"
    extension.mkdir(parents=True)
    (spec,) = (m for m in manifest["modules"] if m["route"] == route_name)
    manifest["modules"] = [spec]
    manifest["module_order"] = [spec["module_id"]]
    spec["factory_entry"] = "catalog_module:Factory"
    manifest_raw = json.dumps(manifest).encode()
    parse_manifest(manifest_raw)
    (extension / "yomihime.manifest.json").write_bytes(manifest_raw)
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
            "-IB",
            "-X",
            "utf8",
            str(args.scripts / "player_delivery_contract.py"),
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
        transport = AioHttpTransport()
        stack.push_async_callback(transport.close)
        key = secrets.token_bytes(32)
        core = CoreRuntime(
            database=work / "db.sqlite",
            extension_root=work / "extensions",
            file_root=work / "files",
            secret_root=work / "secrets",
            secret_codec=AESGCMSecretCodec(SimpleNamespace(get_key=lambda: key)),
            http_transport=transport,
            renderer=_Renderer(),
            message_port=_MessagePort(),
            display_limits=sdk.DisplayLimits(2, 4096),
            admin_context_validator=lambda *_: False,
            host_ingress_validator=ingress.validate,
            host_message_current_validator=ingress.current,
            config_principal_id="fixture",
            identity_namespace="fixture",
            pump_interval=3600,
            cleanup_timeout=10,
            managed_module_owners={owner},
        )
        await core.start()
        stack.push_async_callback(core.close, timeout=15)
        admin = core.admin_authorization.register_source(
            "catalog-fixture",
            resources=core.admin_operations.module_resources(),
            operations={AdminOperation.SET_ENABLED},
        )
        request = object()
        proof = admin.issue(
            subject="catalog-fixture",
            request=request,
            expiry=time.time() + 60,
            operations=admin.operations,
            resources=admin.resources,
            live=lambda actual: actual is request,
        )
        try:
            await core.admin_operations.set_enabled(
                None,
                owner,
                True,
                expected_registry_revision=core.registry.snapshot().revision,
                authorization=proof,
            )
        finally:
            admin.end(proof)
        rows = []
        if dataset:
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
            event = _Event(
                "GroupMessage"
                if (not dataset and route == "query")
                else "FriendMessage",
                message="/ygl " + route_name + " " + route + " " + text,
            )
            event.sender = "catalog-public-fixture"
            event.conversation = (
                "catalog-public-group" if route == "query" else event.sender
            )
            start = len(journal)
            outcome = await core.invoke_command(
                owner, route, {"text": text}, ingress=ingress.make(event)
            )
            result = outcome.result
            blocks = (
                []
                if result.document is None
                else [
                    dict(text=b.text) if b.kind == "text" else dict(kind=b.kind)
                    for b in result.document.ordered_blocks
                ]
            )
            if dataset and result.document:
                blocks = dataset.document_parts(result.document)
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
        members_verified=len(members),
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
    from contracts.support.native_contract import REFERENCE_COMMIT

    assert native["reference"] == REFERENCE_COMMIT
    assert native["verified_blobs"] == native["manifest_blobs"] == 1592
    assert [row["input"] for row in native["cases"]] == [*CASES, LOCAL_COMMAND]
    assert record["snapshot"] == native["snapshot"]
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


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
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


def main():
    args = arguments()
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
        allowed = {
            "WINDIR",
            "SYSTEMROOT",
            "PATH",
            "LANG",
            "PROCESSOR_ARCHITECTURE",
            "PROCESSOR_ARCHITEW6432",
        }
        env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
        env.update(
            {
                key: str(home)
                for key in (
                    "TEMP",
                    "TMP",
                    "HOME",
                    "APPDATA",
                    "LOCALAPPDATA",
                    "USERPROFILE",
                    "XDG_CACHE_HOME",
                )
            }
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
                        "-IB",
                        "-X",
                        "utf8",
                        __file__,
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


if __name__ == "__main__":
    main()
