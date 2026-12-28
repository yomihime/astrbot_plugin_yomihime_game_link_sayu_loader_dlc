"""Check a built candidate against a local Core SDK, outside a running Host."""

import argparse
import asyncio
import base64
import hashlib
import importlib
import json
from io import BytesIO
import sys
import tempfile
import zipfile
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from build_local import ROOT, ROOT_NAME


@asynccontextmanager
async def managed_card_renderer(font_module, renderer_type, fixture):
    """Start the host's font service with the pinned font in isolated storage."""
    raw = fixture.read_bytes()
    if (
        len(raw) != font_module.FONT_SIZE
        or hashlib.sha256(raw).hexdigest() != font_module.FONT_SHA256
    ):
        raise ValueError("Core test font differs from the paired release")
    with tempfile.TemporaryDirectory(prefix="sayu-font-") as directory:
        root = Path(directory)
        (root / font_module.FONT_FILENAME).write_bytes(raw)
        manager = font_module.ManagedFont(root)
        manager.start()
        try:
            async with asyncio.timeout(10):
                while manager.status()["state"] == "checking":
                    await asyncio.sleep(0.01)
            status = manager.status()
            if status["source"] != "canonical" or status["state"] != "ready":
                raise RuntimeError("Core did not load the verified test font")
            yield renderer_type(font_provider_factory=manager.provider)
        finally:
            await manager.close()


def verify_damage_chart_pages(original, document, renderer, sdk):
    """Build the expected public pages independently from the locked native JPEG."""
    from PIL import Image

    with Image.open(BytesIO(original)) as image:
        source = image.convert("RGB")
    assert source.size == (1073, 1920)
    expected_items = []
    for top in range(0, source.height, 128):
        for left in range(0, source.width, 90):
            right = min(source.width, left + 90)
            tile = source.crop((left, top, right, top + 128)).convert("RGBA")
            pixels = Image.new("RGBA", (90, 128))
            pixels.paste(tile, (0, 0))
            with BytesIO() as stream:
                pixels.save(stream, "PNG")
                asset = sdk.cards.Asset("png", stream.getvalue())
            rank = len(expected_items) + 1
            expected_items.append(sdk.cards.DenseCollageItem(str(rank), 1, asset))
    collage = sdk.cards.DenseCollage(
        tuple(expected_items), columns=12, cell_width=90, cell_height=128,
        max_height=1024, max_pages=8, fit="contain",
    )
    expected = replace(
        document,
        card=sdk.cards.Document(
            "gs伤害乘区", (collage,), width=1080,
            subtitle="同一张原图按从上到下的顺序阅读",
        ),
    )
    audience = sdk.DisplayAudience.PUBLIC
    observed = renderer(document, audience=audience).bitmaps
    reference = renderer(expected, audience=audience).bitmaps
    assert len(observed) == len(reference) == 2
    assert [page.content for page in observed] == [page.content for page in reference]
    return [hashlib.sha256(page.content).hexdigest() for page in observed]


async def check(core, cases, list_commands=False, font_fixture=None):
    sys.path.insert(0, str(core.parent))

    def load(name):
        return importlib.import_module(core.name + "." + name)

    protocol = load("extensions.hot_update_protocol")
    sdk = load("yomihime_game_link_sdk")
    validate = load("core.contracts.validation_boundary").validate_contract
    rendering = load("presentation.rendering")
    renderer = rendering.GenericDisplayRenderer(
        rendering.RenderingBounds(3000, 100, 32, 50, 1, 1, 1, 32, 8)
    )

    async def rendered_text(doc):
        audience = sdk.DisplayAudience(doc.privacy.value)
        output = await renderer.render(
            doc, limits=sdk.DisplayLimits(2, 4096), audience=audience
        )
        prefix = f"{doc.title}\n{doc.subject}\n"
        assert output.text.startswith(prefix)
        return output.text[len(prefix) :]

    async with AsyncExitStack() as cleanup:
        temp = cleanup.enter_context(tempfile.TemporaryDirectory(prefix="sayu-check-"))
        with zipfile.ZipFile(ROOT / "dist" / (ROOT_NAME + ".zip")) as candidate:
            release = protocol.parse_release(candidate.read("release.json"))
            for row in release["files"]:
                assert (
                    hashlib.sha256(candidate.read(row["path"])).hexdigest()
                    == row["sha256"]
                )
            descriptor = protocol.parse_plugin_descriptor(
                candidate.read("ygl-plugin.json")
            )
            envelope = protocol.parse_package_manifest(
                candidate.read(descriptor["manifest"]), host_install=True
            )
            manifest = load("extensions.disk_manifest").parse_manifest(
                protocol.b05_manifest_bytes(envelope)
            )
            candidate.extractall(temp)
        sys.path.insert(0, str(Path(temp) / "packages"))
        sys.modules["sayu_loader._api_v2"] = sdk
        runtime = importlib.import_module("sayu_loader.sayu.runtime")
        runtime.WORKERS = {
            key: (*binding[:-1], str(Path(temp) / "test-data" / key))
            for key, binding in runtime.WORKERS.items()
        }
        manifests = {m.route: m for m in manifest.modules}
        # An opaque upstream callback can update its private profile. A host
        # must never offer these routes as read-only tools or public Web previews.
        for game in manifests.values():
            for capability in game.capabilities:
                assert capability.effect.value == "write"
                assert capability.invocation_policy.value == "command_only"
        modules = {}
        handlers = {}
        contexts = {}

        def command_scope(view):
            async def command_input():
                return sdk.CommandInput(message_ref=view.invocation_id)

            return SimpleNamespace(
                invocation=view,
                message=SimpleNamespace(command_input=command_input),
                http=SimpleNamespace(),
            )

        def reply_parts(result):
            assert result.document is None
            (frame,) = result.command_reply.frames
            return tuple(
                child for part in frame
                for child in (part.data if part.kind == "forward" else (part,))
            )

        def text_segments(parts):
            assert parts and all(part.kind == "text" for part in parts)
            return tuple(part.data for part in parts)

        async def start(route):
            meta = manifests[route]
            mod, factory = meta.factory_entry.split(":")
            contexts[route] = context = sdk.InvocationView(
                f"regression-{route}", sdk.InvocationOrigin.COMMAND,
                "fixture-owner", "fixture-dm", manifest.global_module_id(meta.module_id),
                1, 1, adapter_id="fixture", capability_id="query",
                conversation_kind=sdk.InvocationConversationKind.DIRECT,
            )

            async def bind(view):
                if view is not context:
                    raise sdk.AccessDenied()
                return command_scope(view)

            instance = await getattr(
                importlib.import_module("sayu_loader." + mod), factory
            )().create(SimpleNamespace(scopes=SimpleNamespace(bind=bind)))
            await instance.start()
            cleanup.push_async_callback(instance.stop)
            ports = instance.handlers().capabilities
            assert set(ports) == {cmd.capability_id for cmd in meta.commands}
            modules[route] = instance
            handlers[route] = ports["query"]

        async def verify(route, text, expected):
            handler = handlers[route]
            result = validate(await handler.invoke(contexts[route], {"text": text}))
            assert result.status == sdk.ResultStatus.SUCCESS, (route, result.error)
            parts = None
            if hasattr(sdk, "CommandReply"):
                parts = reply_parts(result)
                # Also exercise the separate document path with no live command
                # or sender grant. A failed exact reply must fail the check above.
                projection = validate(await handler.invoke(None, {"text": text}))
                assert projection.status == sdk.ResultStatus.SUCCESS, (route, projection.error)
                assert projection.privacy == result.privacy
                doc = projection.document
            else:
                doc = result.document
            assert doc is not None
            if route == "sayugs":
                with zipfile.ZipFile(runtime.WORKERS["genshin"][3]) as original:
                    raw = original.read(
                        "GenshinUID/GenshinUID/genshinuid_etcimg/img_data/伤害乘区.jpg"
                    )
                assert hashlib.sha256(raw).hexdigest() == expected
                if parts is not None:
                    (part,) = parts
                    assert part.kind == "image" and part.data == raw
                fonts = load("services.managed_font")
                fixture = font_fixture or core / "presentation/assets/fonts" / fonts.FONT_FILENAME
                async with managed_card_renderer(
                    fonts, load("presentation.command_card").CommandCardRenderer, fixture
                ) as image_renderer:
                    pages = verify_damage_chart_pages(raw, doc, image_renderer, sdk)
                return f"{route} JPEG bytes={len(raw)} sha256={expected}, Core pages={pages}"
            message = await rendered_text(doc)
            assert expected in message, (route, message)
            if parts is not None:
                # A display document separates text segments with a blank line.
                # Preserve each segment's own newlines, including forward nodes.
                assert "\n\n".join(text_segments(parts)) == message, route
            if route == "sayuww":
                assert doc.privacy == sdk.Privacy.PRIVATE
                digest = hashlib.sha256(message.encode()).hexdigest()
                assert (
                    digest
                    == "d5e492abb7eee0f4a8971c135f8f4df3d54d081565f20ca12713d3b6977889c4"
                )
                return f"{route} {message.splitlines()[0]}, {len(message)} chars, sha256={digest}"
            return f"{route} {message}"

        for route in cases:
            await start(route)

        for route, module in modules.items():
            inventory = await asyncio.wait_for(
                module.exchange({"op": "inventory", "list_triggers": list_commands}), 30
            )
            counts = inventory["registered"]
            assert counts["handlers"] > 1 and counts["triggers"] >= counts["handlers"]
            print(
                route,
                counts,
                "module import errors",
                {name: error for name, error in inventory["modules"].items() if error},
            )

            if list_commands:
                for trigger in inventory["triggers"]:
                    print(route, json.dumps(trigger, ensure_ascii=False))
        if list_commands:
            for module in modules.values():
                await module.stop()
            return

        # These SDK boundary checks use synthetic messages, never blind samples.
        public = handlers["sayugs"]
        bitmap = b"\x89PNG\r\n\x1a\nfixture"
        encoded = base64.b64encode(bitmap).decode()
        mixed = await public.document(
            None,
            "test",
            [{"text": "first"}, {"image": encoded}, {"text": "last"}],
            sdk.Privacy.PUBLIC,
        )
        assert mixed.card.blocks[0].content == "first"
        assert mixed.card.blocks[1].asset.content == bitmap
        assert mixed.card.blocks[2].content == "last"
        assert await rendered_text(mixed) == "first\n\nlast\n\n图片未显示。"
        assignments = "委托一\n委托二\n委托三\n委托四"
        for privacy in (sdk.Privacy.PRIVATE, sdk.Privacy.PUBLIC):
            for body in (
                assignments,
                "\n".join(f"line {i}" if i % 4 else "" for i in range(1, 140)),
                "row\n" * 51 + "\n  \nlast",
            ):
                doc = await public.document(None, "test", [{"text": body}], privacy)
                assert all(
                    not isinstance(block, sdk.TextBlock) or block.text.strip()
                    for block in doc.ordered_blocks
                )
                assert await rendered_text(doc) == body
        with patch.object(
            public.module,
            "exchange",
            AsyncMock(return_value={"parts": [{"text": "line\n" * 199}]}),
        ):
            too_many = await public.invoke(None, {"text": "test"})
        assert (
            too_many.status is sdk.ResultStatus.ERROR
            and too_many.error.code is sdk.ErrorCode.UNSUPPORTED
        )
        extra_images = {"parts": [{"image": encoded}, {"image": encoded}]}
        with patch.object(
            public.module, "exchange", AsyncMock(return_value=extra_images)
        ):
            rejected = await public.invoke(None, {"text": "test"})
        assert rejected.status is sdk.ResultStatus.ERROR
        assert rejected.error.code is sdk.ErrorCode.UNSUPPORTED
        ctx = SimpleNamespace(
            actor_id="test-user",
            invocation_id="event",
            conversation_id="room",
            conversation_kind="group",
        )
        event = modules["sayugs"].event(ctx)
        assert all(event.values()) and event == modules["sayugs"].event(ctx)
        assert event["actor_id"] != ctx.actor_id
        assert event != modules["sayusr"].event(ctx)
        ctx.conversation_kind = None
        assert not modules["sayugs"].event(ctx)["group_id"]
        print(
            *await asyncio.gather(
                *(verify(route, *args) for route, args in cases.items())
            ),
            sep="\n",
        )
        # The owner transport projects the same upstream JPEG into a bounded PNG.
        genshin = modules["sayugs"]
        private_handler = genshin.handlers().capabilities["direct"]
        uid = "000007319"
        command = {"text": f"gs绑定UID{uid}"}
        issued = sdk.InvocationView(
            "uid-fixture",
            sdk.InvocationOrigin.COMMAND,
            "sample-user",
            "sample-dm",
            manifest.global_module_id(manifests["sayugs"].module_id),
            1,
            1,
            adapter_id="fixture",
            capability_id="direct",
            conversation_kind=sdk.InvocationConversationKind.DIRECT,
        )
        bound = AsyncMock(return_value=command_scope(issued))
        with patch.object(
            genshin, "services", SimpleNamespace(scopes=SimpleNamespace(bind=bound))
        ):
            for expected in (f"绑定UID{uid}成功！", f"UID{uid}已经绑定过了！"):
                result = validate(await private_handler.invoke(issued, command))
                assert result.status is sdk.ResultStatus.SUCCESS
                assert result.privacy == sdk.Privacy.PRIVATE
                if hasattr(sdk, "CommandReply"):
                    assert text_segments(reply_parts(result)) == (expected,)
                else:
                    assert await rendered_text(result.document) == expected
            assert bound.await_count == 2
            bound.return_value = SimpleNamespace(invocation=None)
            try:
                await private_handler.invoke(issued, command)
            except sdk.AccessDenied:
                pass
            else:
                raise AssertionError("accepted a scope with a different invocation")
            forged = await public.invoke(None, {**command, "owner_action": True})
            assert forged.status is sdk.ResultStatus.ERROR
            assert bound.await_count == 3
        direct = await genshin.exchange(
            {
                "text": cases["sayugs"][0],
                "event": genshin.event(None, True),
                "private_image": True,
            }
        )
        png = base64.b64decode(direct["parts"][0]["image"], validate=True)
        assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) <= 4 * 1024 * 1024
        for route, text in (
            ("sayusr", "gs伤害乘区"),
            ("sayugs", "ww抽卡帮助"),
            ("sayuww", "sr三月七别名"),
        ):
            negative = await handlers[route].invoke(contexts[route], {"text": text})
            assert negative.status == sdk.ResultStatus.ERROR
        # A stopped generation must reject its existing handler. Its sibling still works.
        retired = handlers["sayusr"]
        old_tree = Path(modules["sayusr"].generation.name)
        await modules["sayusr"].stop()
        assert not old_tree.exists()
        try:
            await retired.invoke(None, {"text": cases["sayusr"][0]})
        except sdk.ServiceUnavailable:
            pass
        else:
            raise AssertionError("retired handler accepted a command")
        await verify("sayugs", *cases["sayugs"])
        await start("sayusr")
        await verify("sayusr", *cases["sayusr"])
        for module in modules.values():
            await module.stop()
        print(
            "SDK lifecycle: retired handler rejected, sibling remained available, replacement returned one reply"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument(
        "--font-fixture", type=Path, help="Core's pinned test font for offline card comparison"
    )
    parser.add_argument(
        "--list-commands",
        action="store_true",
        help="List the built candidate's upstream registrations without dispatching any chat command.",
    )
    args = parser.parse_args()
    cases = json.loads((ROOT / "profiles/cases.json").read_bytes())
    asyncio.run(check(args.core.resolve(), cases, args.list_commands, args.font_fixture))
