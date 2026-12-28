"""Compare four modules in one offline CoreRuntime using verified Core and DLC archives.

Run with the paired Core test dependencies and pinned AstrBot contract source.
The isolated fixture supplies synthetic events, FF14 item data and an in-memory
chat context. The worker, commands, renderer and message port run normally.
"""

import argparse
import asyncio
from dataclasses import replace
import hashlib
from io import BytesIO
import ipaddress
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

def local_host(host):
    if host is None or host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def loopback(event, args):
    if event in ("socket.connect", "socket.bind", "socket.sendto"):
        addr = args[1] if event != "socket.sendto" else args[-1]
        if not isinstance(addr, tuple) or not local_host(addr[0]):
            raise PermissionError("only loopback sockets in the integration fixture")
    if event in (
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyaddr",
    ) and not local_host(args[0]):
        raise PermissionError("no external name resolution in the integration fixture")
    if event == "socket.sendmsg":
        raise PermissionError("datagram outside this fixture")


def sha(data):
    return hashlib.sha256(data).hexdigest()


PROFILES = {"sayusr": "starrail", "sayugs": "genshin", "sayuww": "waves"}
owners = {r: "sayu_loader/" + r for r in PROFILES} | {"ff14": "ff14/ff14"}


def fixture_source(checkout, commit, root):
    """Use the exact test inputs of an archived host without switching branches."""
    head = subprocess.check_output([*checkout, "rev-parse", "HEAD"], text=True).strip()
    if commit == head:
        subprocess.run([*checkout, "diff", "--quiet", "HEAD", "--"], check=True)
        return Path(checkout[-1])
    if len(commit) != 40 or any(c not in "0123456789abcdef" for c in commit):
        raise ValueError("expected a full Core commit")
    assert subprocess.check_output(
        [*checkout, "rev-parse", "--verify", commit + "^{commit}"], text=True
    ).strip() == commit
    tree = subprocess.check_output([
        *checkout, "ls-tree", "-rz", commit, "--", "tests", "scripts", "pages/frontend/src/asset-paths.json",
    ])
    entries = [row.split(b"\t", 1) for row in tree.split(b"\0") if row]
    ids = [meta.split()[2] for meta, _ in entries]
    blobs = BytesIO(subprocess.check_output(
        [*checkout, "cat-file", "--batch"], input=b"\n".join(ids) + b"\n",
    ))
    target = root / "fixture-source"
    for (meta, name), oid in zip(entries, ids, strict=True):
        path = target / name.decode("utf8")
        if (meta.split()[0] not in (b"100644", b"100755")
                or not path.resolve().is_relative_to(target) or b":" in name or b"\\" in name):
            raise ValueError("unexpected Core test entry")
        actual, kind, size = blobs.readline().split()
        assert actual == oid and kind == b"blob"
        data = blobs.read(int(size))
        assert len(data) == int(size) and blobs.read(1) == b"\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(data)
    return target


async def exercise(args, root):
    from contracts.delivery.player_delivery_contract import core_test_root
    from contracts.integration.check_local import managed_card_renderer, verify_damage_chart_pages

    checkout = ["git", "-C", str(args.core)]
    args.core = fixture_source(checkout, args.core_commit, root)
    core_root = core_test_root(args, root)
    sys.path.insert(0, str(core_root))
    import tests
    import yomihime_game_link_sdk as sdk
    from tests.host.test_astrbot_runtime import (
        _Event,
        _ItemReplyTransport,
        _Plain,
        _MessageChain,
        _Context,
    )
    from tests.host.assembly_contract import selected_assembly
    from ygl_test_subject.adapters.astrbot.message_port import AstrBotMessagePort
    from ygl_test_subject.yomihime_game_link_sdk.contexts import InvocationOrigin
    from ygl_test_subject.adapters.astrbot.runtime import _AstrBotMessageIngress, _MessageReceipts
    from ygl_test_subject.core.contracts.administration import AdminOperation
    from ygl_test_subject.extensions.hot_update_protocol import (
        b05_manifest_bytes,
        parse_package_manifest,
        parse_release,
    )
    from ygl_test_subject.infrastructure.secret_codec import AESGCMSecretCodec
    from ygl_test_subject.presentation.rendering import GenericDisplayRenderer, RenderingBounds
    from ygl_test_subject.presentation.command_card import CommandCardRenderer
    from ygl_test_subject.services.core_runtime import CoreRuntime, HostIngressUnavailable
    from ygl_test_subject.services import managed_font

    assert (
        Path(tests.__file__).resolve().parent.parent == core_root
        and Path(sdk.__file__).resolve().is_relative_to(core_root)
        and Path(sys.modules[CoreRuntime.__module__].__file__).resolve().is_relative_to(core_root)
    )
    frozen = args.package.read_bytes()
    assert sha(frozen) == args.sha256
    with ZipFile(BytesIO(frozen)) as z:
        members = parse_release(z.read("release.json"))["files"]
        for item in members:
            assert sha(z.read(item["path"])) == item["sha256"]
        manifest = json.loads(
            b05_manifest_bytes(
                parse_package_manifest(
                    z.read("packages/sayu_loader/yomihime.manifest.json"), host_install=True
                )
            )
        )
        z.extractall(root / "sealed")
    sys.path.insert(0, str(root / "sealed/packages"))
    sys.modules["sayu_loader._api_v2"] = sdk
    from sayu_loader.sayu import module as loader

    assert Path(loader.__file__).resolve().is_relative_to(root / "sealed/packages")

    ext = root / "extensions"
    dlc = ext / "sayu_loader"
    dlc.mkdir(parents=True)
    snapshots = json.loads((ROOT / "profiles/lock.json").read_bytes())
    lock = {}
    launched = []
    # The package already passed manifest validation. Only relocate the fixture
    # data paths and bridge the package namespace to Core's directory loader.
    for spec in manifest["modules"]:
        route = spec["route"]
        key = PROFILES[route]
        binding = loader.WORKERS[key]
        for path, digest in (binding[1:3], binding[3:5]):
            assert sha(Path(path).read_bytes()) == digest
        assert snapshots[key]["snapshot_sha256"] == binding[4]
        lock[key] = binding[2]
        profile = root / "test-data" / key
        assert profile.resolve() != Path(binding[-1]).resolve()
        loader.WORKERS[key] = (*binding[:-1], str(profile))
        entry = spec["factory_entry"]
        module, symbol = entry.split(":")
        assert module == "sayu.module" and symbol.isidentifier()
        shim = "factory_" + key
        spec["factory_entry"] = shim + ":Factory"
        (dlc / (shim + ".py")).write_text(
            "from sayu_loader." + module + " import " + symbol + " as Factory\n", encoding="utf8"
        )
    (dlc / "yomihime.manifest.json").write_text(json.dumps(manifest), encoding="utf8")
    shutil.copytree(
        core_root / "modules/ff14", ext / "ff14", ignore=shutil.ignore_patterns("__pycache__")
    )
    expected_cases = json.loads((ROOT / "profiles/cases.json").read_bytes())
    with ZipFile(loader.WORKERS["genshin"][3]) as z:
        original = z.read("GenshinUID/GenshinUID/genshinuid_etcimg/img_data/伤害乘区.jpg")
    assert sha(original) == expected_cases["sayugs"][1]
    spawn = asyncio.create_subprocess_exec

    async def guarded(exe, flag, bytecode, archive, source, data, **kw):
        key = Path(data).name
        assert (
            Path(data).resolve() == root / "test-data" / key
            and lock[key] == sha(Path(archive).read_bytes())
            and (flag, bytecode) == ("-I", "-B")
        )
        proc = await spawn(
            exe,
            "-IB",
            "-X",
            "utf8",
            str(ROOT / "tests/contracts/delivery/player_delivery_contract.py"),
            "--worker-child",
            str(archive),
            str(source),
            str(data),
            **kw,
        )
        launched.append((key, proc))
        return proc

    ing = _AstrBotMessageIngress(object(), _MessageReceipts(), lambda *_: False)
    key = secrets.token_bytes(32)
    receipt = {
        "core_archive": args.core_archive_sha256,
        "core": args.core_commit,
        "package": args.sha256,
        "workers": lock,
        "release_members": len(members),
        "phases": [],
    }
    assembly = selected_assembly(principal_id="fixture-config")

    # The empty card makes no game requests. Offer declared external sources
    # only in the positive fixture, then let real Core admission evaluate them.
    account_sources = {
        (owners[spec["route"]], source["source_id"])
        for spec in manifest["modules"] for source in spec.get("sources", ())
    }

    async def open_core():
        context = _Context()
        http = _ItemReplyTransport()
        port = AstrBotMessagePort(
            context,
            plain_factory=_Plain,
            chain_factory=lambda parts: _MessageChain(list(parts)),
            image_factory=lambda blob: SimpleNamespace(bitmap=blob),
            command_current=lambda ingress: core.accepting
            and ing.validate(InvocationOrigin.COMMAND, ingress),
        )

        async def health(module, source):
            if (args.private_cards or args.reject_cards) and (module, source) in account_sources:
                return sdk.CapabilityHealth(sdk.HealthStatus.AVAILABLE)
            supported = module == "ff14/ff14" and source in {
                "xivapi_items",
                "garland_items",
                "ff14_calendar_primary",
            }
            return sdk.CapabilityHealth(
                sdk.HealthStatus.AVAILABLE if supported else sdk.HealthStatus.UNAVAILABLE
            )

        core = CoreRuntime(
            database=root / "core.sqlite",
            extension_root=ext,
            file_root=root / "files",
            secret_root=root / "secrets",
            secret_codec=AESGCMSecretCodec(SimpleNamespace(get_key=lambda: key)),
            renderer=GenericDisplayRenderer(RenderingBounds(4000, 150, 64, 100, 1, 1, 1, 64, 16)),
            command_card_renderer=card,
            message_port=port,
            http_transport=http,
            source_health=health,
            display_limits=sdk.DisplayLimits(4, 16384),
            admin_context_validator=lambda *_: False,
            host_ingress_validator=ing.validate,
            host_message_current_validator=ing.current,
            config_principal_id="fixture-config",
            identity_namespace="fixture",
            pump_interval=3600,
            command_timeout=4 if args.interrupt else 45,
            cleanup_timeout=12,
            managed_module_owners=set(owners.values()),
            trusted_bundled_manifests=assembly.manifests,
            diagnostic_policies=assembly.diagnostic_policies,
            collector_timeouts=assembly.collector_timeouts,
        )
        start = await core.start()
        assert not start.extension_failures, str(start.extension_failures)
        admin = core.admin_authorization.register_source(
            "four-game-fixture",
            resources=core.admin_operations.module_resources(),
            operations={AdminOperation.SET_ENABLED},
        )

        async def enable(route, on):
            request = object()
            proof = admin.issue(
                subject="fixture",
                request=request,
                expiry=time.time() + 60,
                operations=admin.operations,
                resources=admin.resources,
                live=lambda actual: actual is request,
            )
            try:
                status = await core.admin_operations.set_enabled(
                    None,
                    owners[route],
                    on,
                    expected_registry_revision=core.registry.snapshot().revision,
                    authorization=proof,
                )
                if not on:
                    assert status.lifecycle.value == "stopped"
                if on:
                    assert status.lifecycle.value == "active", (route, status.lifecycle.value)
            finally:
                admin.end(proof)

        return core, context, enable

    async def command(route, phase, gate=None):
        text = expected_cases[route][0] if route in PROFILES else "100"
        cap = "item" if route == "ff14" else "query"
        event = _Event("FriendMessage", context=port, message=f"/ygl {route} {cap} {text}")
        event.get_platform_name = lambda: "webchat"
        event.sender = event.conversation = "synthetic-" + phase + "-" + route
        if gate is not None:
            await gate.wait()
        return await core.invoke_command(
            owners[route], cap, {"query": text} if route == "ff14" else {"text": text}, ingress=ing.make(event)
        )

    async def private_cards(phase):
        # These are real owner deliveries. Keep the same synthetic owner across
        # disable and fresh activation. Never persist the card or the identity.
        for route in PROFILES:
            text = "core绑定信息"
            event = _Event("FriendMessage", context=port, message=f"/ygl {route} account {text}")
            event.sender = event.conversation = "synthetic-owner"
            offset = len(port.calls)
            rejected = []

            def observe(frame, action, arg):
                if frame.f_code is not loader.Command.invoke.__code__:
                    return None
                frame.f_trace_lines = False
                if action == "exception" and isinstance(arg[1], sdk.AccessDenied):
                    rejected.append(frame.f_locals["request"]["event"]["conversation_kind"])
                return observe

            previous = sys.gettrace()
            try:
                if args.reject_cards:
                    sys.settrace(observe)
                result = await core.invoke_command(
                    owners[route], "account", {"text": text}, ingress=ing.make(event)
                )
            finally:
                if args.reject_cards:
                    sys.settrace(previous)
            calls = port.calls[offset:]
            images = [part.bitmap for _, chain in calls for part in chain.chain if hasattr(part, "bitmap")]
            assert result.result is not None, (route, result.output.status, result.output.error_code)
            status, output = result.result.status.value, result.output.status.value
            if args.reject_cards:
                assert rejected == [""] and not images and status == "error", (route, rejected, status)
                receipt["phases"].append(dict(phase=phase, route=route, status=status,
                                              output=output, missing_conversation_kind=True))
                continue
            assert (status, output) == ("success", "sent"), (route, status, output)
            assert len(calls) == len(images) == 1, (route, len(calls), len(images))
            if hasattr(sdk, "CommandReply"):
                from PIL import Image

                ((part,),) = result.result.command_reply.frames
                assert part.kind == "image" and part.data == images[0]
                assert result.result.privacy.value == "private" and result.result.document is None
                with Image.open(BytesIO(images[0]), formats=["PNG", "JPEG"]) as picture:
                    picture.load()
                    assert min(picture.size) > 1
            else:
                assert images[0].startswith(b"\x89PNG\r\n\x1a\n")
            receipt["phases"].append(dict(phase=phase, route=route, status=status, output=output,
                                          image_sha256=sha(images[0])))

    async def batch(core, port, phase, off=False):
        gate = asyncio.Barrier(len(owners))
        offset = len(port.calls)

        async def call(route):
            conversation = "synthetic-" + phase + "-" + route
            try:
                out = await command(route, phase, gate)
            except PermissionError as error:
                assert off and route in PROFILES and str(error) == "module is disabled", (
                    phase,
                    route,
                    type(error).__name__,
                )
                assert not core.registry.snapshot().module(owners[route]).enabled
                return route, {"status": "unavailable", "reason": "module_disabled"}, conversation, None
            except HostIngressUnavailable:
                assert off and route in PROFILES
                assert not core.registry.snapshot().module(owners[route]).enabled
                return route, {"status": "unavailable"}, conversation, None
            # Core's own Copper Ore HTTP fixture has no acquisition routes.
            # Preserve that partial result along with the exact host-visible card.
            expected = "partial_success" if route == "ff14" else "success"
            assert out.result is not None, (route, out.output.status, out.output.error_code)
            assert out.result.status.value == expected, (route, out.result.status, out.result.error)
            assert not off or route == "ff14"
            return (
                route,
                {"status": out.result.status.value, "output": out.output.status.value},
                conversation,
                out.result,
            )

        done = await asyncio.gather(*(call(r) for r in owners))
        assert len(port.calls) - offset == (1 if off else len(owners))
        results = {}
        for route, fact, conversation, result in done:
            sent = [
                p for session, p in port.calls[offset:] if session.rsplit(":", 1)[-1] == conversation
            ]
            if fact["status"] == "unavailable":
                assert off and route in PROFILES and not sent
            else:
                assert fact["output"] == "sent" and len(sent) == 1, (route, len(sent))
                parts = sent[0].chain
                msg = "\n".join(c.text for c in parts if isinstance(c, _Plain))
                bitmap = [c.bitmap for c in parts if hasattr(c, "bitmap")]
                fact["text_sha256"] = sha(msg.encode())
                fact["pages"] = [sha(b) for b in bitmap]
                fact["messages"] = len(sent)
                if route in PROFILES and hasattr(sdk, "CommandReply"):
                    frame, = result.command_reply.frames
                    assert result.document is None
                    entries = [
                        child for outer in frame
                        for child in (outer.data if outer.kind == "forward" else (outer,))
                    ]
                    assert [("text", c.text) if isinstance(c, _Plain) else ("image", c.bitmap)
                            for c in parts] == [(p.kind, p.data) for p in entries]
                    if route == "sayugs":
                        part, = entries
                        assert part.kind == "image" and part.data == original
                        assert bitmap == [original] and not msg
                    else:
                        assert entries and all(p.kind == "text" for p in entries) and not bitmap
                        assert expected_cases[route][1] in msg
                    results[route] = fact
                    continue
                doc = result.document
                audience = sdk.DisplayAudience(doc.privacy.value)
                if route == "sayugs":
                    assert fact["pages"] == verify_damage_chart_pages(original, doc, card, sdk)
                else:
                    content = await GenericDisplayRenderer(
                        RenderingBounds(4000, 150, 64, 100, 1, 1, 1, 64, 16)
                    ).render(doc, limits=sdk.DisplayLimits(4, 16384), audience=audience)
                    expected_text = "Copper Ore" if route == "ff14" else expected_cases[route][1]
                    assert expected_text in content.text, route
                    if bitmap:
                        theme = {}
                        if doc.card is not None:
                            style = await core.theme_settings.current(owners[route])
                            theme = {"core_theme": style.core_theme, "module_theme": style.module_theme}
                            if doc.card.logo is None:
                                source_logo = await core._command_card_logo(owners[route])
                                doc = replace(doc, card=replace(doc.card, logo=source_logo))
                                fact["registered_logo"] = source_logo is not None
                        projection = card(doc, audience=audience, **theme)
                        expected_bitmap = [
                            sha(b.content)
                            for b in (
                                projection.bitmaps
                                or ((projection.bitmap,) if projection.bitmap else ())
                            )
                        ]
                        assert fact["pages"] == expected_bitmap, (route, fact["pages"], expected_bitmap)
                    else:
                        assert expected_text in msg, (route, len(msg))
                    fact["document_text_sha256"] = sha(content.text.encode())
            results[route] = fact
        receipt["phases"].append({"phase": phase, "concurrent_routes": gate.parties, "routes": results})
        print(phase, "ok", flush=True)

    async def interrupt(case):
        """Hold one complete real reply on the pipe, without replacing the handler or its result."""
        worker = [proc for game, proc in launched if game == "starrail"][-1]
        read, write = loader.read_frame, asyncio.StreamWriter.write
        arrived, cancelled, ready = asyncio.Event(), asyncio.Event(), asyncio.Event()
        submissions = []
        start = len(port.calls)

        async def delay(proc):
            reply = await read(proc)
            if proc is worker and ("frames" if hasattr(sdk, "CommandReply") else "parts") in reply:
                arrived.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            if reply.get("ready") and any(p is proc and name == "starrail" for name, p in launched):
                ready.set()
            return reply

        def count(writer, data):
            if any(p.stdin is writer and name == "starrail" for name, p in launched):
                if json.loads(data).get("text") == expected_cases["sayusr"][0]:
                    submissions.append(1)
            return write(writer, data)

        def received(phase, route):
            target = "synthetic-" + phase + "-" + route
            return [chain.chain for dest, chain in port.calls[start:] if dest.rsplit(":", 1)[-1] == target]

        async def verify(outcome, phase, route, status, expected):
            assert outcome.result.status.value == status and outcome.output.status.value == "sent"
            if route in PROFILES and hasattr(sdk, "CommandReply"):
                frame, = outcome.result.command_reply.frames
                part, = frame
                chain, = received(phase, route)
                assert len(chain) == 1 and isinstance(chain[0], _Plain)
                assert part.kind == "text" and part.data == chain[0].text and expected in part.data
                return
            doc = outcome.result.document
            text = await GenericDisplayRenderer(RenderingBounds(4000, 150, 64, 100, 1, 1, 1, 64, 16)).render(
                doc, limits=sdk.DisplayLimits(4, 16384), audience=sdk.DisplayAudience(doc.privacy.value)
            )
            assert expected in text.text
            parts, = received(phase, route)
            assert any(hasattr(p, "bitmap") or isinstance(p, _Plain) and expected in p.text for p in parts)

        with patch.object(loader, "read_frame", delay), patch.object(asyncio.StreamWriter, "write", count):
            task = asyncio.create_task(command("sayusr", case))
            children = [task]
            try:
                await asyncio.wait_for(arrived.wait(), 8)
                sibling = asyncio.create_task(command("ff14", case))
                children.append(sibling)
                if case == "disable":
                    await asyncio.wait_for(enable("sayusr", False), 15)
                result, ff = await asyncio.wait_for(asyncio.gather(task, sibling, return_exceptions=True), 16)
                await verify(ff, case, "ff14", "partial_success", "Copper Ore")
                if case == "disable":
                    assert isinstance(result, asyncio.CancelledError)
                    reason = "cancelled"
                    await enable("sayusr", True)
                else:
                    assert result.result.status.value == "error" and result.output.status.value == "failed"
                    reason = result.result.error.code.value
                    assert reason in ("module_unavailable", "timeout")
                await asyncio.wait_for(worker.wait(), 12)
                await asyncio.wait_for(ready.wait(), 70)
                assert cancelled.is_set() and len(submissions) == 1
                for chain in received(case, "sayusr"):
                    assert not any(hasattr(p, "bitmap") or isinstance(p, _Plain)
                                   and expected_cases["sayusr"][1] in p.text for p in chain)
                successor = [proc for game, proc in launched if game == "starrail"][-1]
                assert successor is not worker and successor.returncode is None
                tag = "recovery-" + case
                recovered = await command("sayusr", tag)
                await verify(recovered, tag, "sayusr", "success", expected_cases["sayusr"][1])
                assert len(submissions) == 2
                receipt["phases"].append(dict(phase=case, reason=reason, held_reply_cancelled=True,
                                              submissions_before_recovery=1, old_worker_exited=True,
                                              sibling_ff14="sent", after_ready="sent"))
                print(case, "ok", flush=True)
            finally:
                for child in children:
                    child.cancel()
                await asyncio.gather(*children, return_exceptions=True)

    async with managed_card_renderer(managed_font, CommandCardRenderer, args.font) as card:
        with patch.object(asyncio, "create_subprocess_exec", guarded):
            core, port, enable = await open_core()
            try:
                for route in owners:
                    await enable(route, True)
                if args.interrupt:
                    for case in ("deadline", "disable"):
                        await interrupt(case)
                elif args.private_cards or args.reject_cards:
                    await private_cards("active")
                    for route in PROFILES:
                        await enable(route, False)
                    assert len(launched) == 3 and all(proc.returncode is not None for _, proc in launched)
                    for route in PROFILES:
                        await enable(route, True)
                    await private_cards("replacement")
                    assert len(launched) == 6
                else:
                    await batch(core, port, "active")
                    assert sorted(k for k, _ in launched) == sorted(PROFILES.values())
                    for route in PROFILES:
                        await enable(route, False)
                    await batch(core, port, "disabled", off=True)
                    assert len(launched) == 3 and all(proc.returncode is not None for _, proc in launched)
                    for route in PROFILES:
                        await enable(route, True)
                    await batch(core, port, "replacement")
                    assert sorted(k for k, _ in launched[3:]) == sorted(PROFILES.values())
            finally:
                await core.close(timeout=30)
    assert all(proc.returncode is not None for _, proc in launched)
    receipt["confirmed_worker_exits"] = len(launched)
    return receipt


def main():
    from contracts.delivery.player_delivery_contract import add_core_archive_options

    if not __debug__:
        raise RuntimeError("This fixture requires enabled assertions")
    parser = argparse.ArgumentParser(description=__doc__)
    add_core_archive_options(parser)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--interrupt", action="store_true",
                       help="withhold a completed worker response until a deadline or explicit disable")
    modes.add_argument("--private-cards", action="store_true",
                       help="deliver empty owner binding cards before and after worker replacement")
    modes.add_argument("--reject-cards", action="store_true",
                       help="use a separate Core archive that omits the direct conversation field, "
                            "then verify rejection. A current Core archive exercises --private-cards")
    for name in ("package", "output", "font", "core"):
        parser.add_argument("--" + name, required=True, type=Path)
    for name in ("core-commit", "sha256"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    if not args.core_archive or not args.core_archive_sha256:
        parser.error("Provide the frozen Core archive and digest")
    sys.addaudithook(loopback)
    with tempfile.TemporaryDirectory(dir=args.output.resolve().parent) as tmp:
        root = Path(tmp).resolve()
        os.environ.update(TEMP=str(root), TMP=str(root), TMPDIR=str(root))
        tempfile.tempdir = str(root)
        result = asyncio.run(exercise(args, root))
    args.output.write_text(json.dumps(result, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
