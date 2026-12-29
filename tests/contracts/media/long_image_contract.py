"""Offline long-image contract through the packaged worker, public SDK card and WebChat sender."""

import asyncio
import base64
import hashlib
import importlib
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image, ImageDraw

from contracts.cli import current_command
from contracts.media.image_contract_fixture import check_poster_pages, check_poster_tiles
from contracts.support.runtime_fixture import install_sample_runtime, private_env

ROOT = Path(__file__).resolve().parents[3]

def digest(data):
    return hashlib.sha256(data).hexdigest()


async def worker_stage(work):
    sys.path.insert(0, str(work / "worker.pyz"))
    import game_profile
    import images
    import sayu_compat
    from worker_storage import install_offline_guard, install_write_guard

    namespace = {"__name__": "contract_worker"}
    with ZipFile(work / "worker.pyz") as archive:
        exec(
            compile(archive.read("__main__.py"), "worker.pyz/__main__.py", "exec"),
            namespace,
        )
    install_offline_guard()
    install_write_guard(work, work / "data")
    fixture = Image.new("RGB", (768, 2519))
    painter = ImageDraw.Draw(fixture)
    for y in range(fixture.height):
        painter.line(
            (0, y, fixture.width - 1, y),
            fill=(y % 251, (y // 251) * 23, (y * 19) % 251),
        )
    for y in range(4, fixture.height - 18, 41):
        painter.text((40, y), str(y), fill="white")
    fixture.save(work / "rows.png")
    encoded = base64.b64encode((work / "rows.png").read_bytes()).decode()
    result = images.prepare_public_parts(
        [{"image": encoded}], work, game_profile.PACKAGE
    )
    (work / "rows.json").write_text(json.dumps(result), encoding="utf8")

    worker = namespace["Worker"](work / "plugins", work / "data")
    await worker.start()
    original = sayu_compat.Bot.send

    async def capture(bot, message, *args, **kwargs):
        if isinstance(message, bytes):
            (work / "help.jpg").write_bytes(message)
        return await original(bot, message, *args, **kwargs)

    sayu_compat.Bot.send = capture
    try:
        random.seed(41)
        reply = await worker.handle(
            {
                "text": "gs帮助",
                "event": {
                    "actor_id": "fixture",
                    "adapter_id": "astrbot",
                    "conversation_kind": "direct",
                    "group_id": "",
                    "message_id": "fixture",
                },
                "private_image": False,
            }
        )
        (work / "help.json").write_text(json.dumps(reply["parts"]), encoding="utf8")
    finally:
        await worker.plugin.stop()


async def render_case(core, work, name):
    def load(module):
        return importlib.import_module(core.name + "." + module)

    sdk = load("yomihime_game_link_sdk")
    install_sample_runtime(sdk)
    adapter = importlib.import_module("sayu_loader.sayu.module")
    handler = adapter.Module("genshin", None).handlers().capabilities["query"]
    parts = json.loads((work / (name + ".json")).read_bytes())
    source_file = work / ("rows.png" if name == "rows" else "help.jpg")
    source = Image.open(source_file).convert("RGB")
    poster = parts[0]["poster"]
    expected = source.resize(
        (poster["width"], poster["height"]), Image.Resampling.LANCZOS
    )
    title = "gs帮助" if name == "help" else "行序图"
    doc = await handler.document(None, title, parts, sdk.Privacy.PUBLIC)
    (page_node,) = doc.card.blocks
    check_poster_tiles(page_node, expected)

    for partial in (
        [{"poster": dict(poster, tiles=poster["tiles"][:-1])}],
        parts + parts,
    ):
        try:
            await handler.document(None, title, partial, sdk.Privacy.PUBLIC)
        except adapter.UnsupportedProjection:
            pass
        else:
            raise AssertionError("partial or duplicate image admitted")
    renderer = load("presentation.command_card")
    fonts = load("presentation.bundled_font")

    def font_provider():
        with patch.object(fonts, "__file__", str(work / "bundled_font.py")):
            return fonts.BundledFontProvider()

    output = renderer.CommandCardRenderer(font_provider_factory=font_provider)(
        doc, audience=sdk.DisplayAudience.PUBLIC
    )
    layout = load("presentation.layout_renderer")
    pages = load("presentation.layout_dense").plan_dense(page_node)
    frames = [bitmap.content for bitmap in output.bitmaps]
    # This renderer supersamples each tile 2x. Exclude only the 3px antialias boundary.
    measured = check_poster_pages(
        layout, font_provider, doc.card, pages, frames, expected,
        limit=6, border=3, check_rows=name == "rows",
    )
    results = []
    for page, frame in zip(measured, frames, strict=True):
        (work / f"{name}-page-{page['page']}.png").write_bytes(frame)
        width, height = page["size"]
        results.append({
            "sha256": page["sha256"], "width": width, "height": height,
            "source_rows": page["rows"], "max_channel_mean_error": page["max_channel_mean_error"],
            "bytes": page["bytes"],
        })
    return {
        "input_sha256": digest(source_file.read_bytes()),
        "source": source.size,
        "content": expected.size,
        "min_scale": min(
            expected.width / source.width, expected.height / source.height
        ),
        "pages": results,
    }


async def webchat_stage(work, astrbot, core):
    from types import SimpleNamespace

    os.environ["ASTRBOT_ROOT"] = str(work)
    sys.path[:0] = [str(astrbot), str(core.parent)]
    from astrbot.api.event import MessageChain
    from astrbot.core.platform.sources.webchat import webchat_event

    ports = importlib.import_module(core.name + ".core.ports")
    message_port = importlib.import_module(core.name + ".adapters.astrbot.message_port")
    ref = ports.ConversationRef(
        "webchat", ports.ConversationKind.DIRECT, "fixture", "webchat"
    )
    target = ports.MessageTarget("fixture", None, ref)

    attachments = work / "attachments"
    attachments.mkdir()
    webchat_event.attachments_dir = str(attachments)
    received = []

    class Queue:
        async def put_back_queue(self, key, message):
            if message["type"] == "image":
                path = attachments / message["data"].removeprefix("[IMAGE]")
                received.append(digest(path.read_bytes()))
            return True

    webchat_event.webchat_queue_mgr = Queue()
    for name in ("rows", "help"):
        pages = tuple(
            page.read_bytes() for page in sorted(work.glob(name + "-page-*.png"))
        )
        digests = [digest(p) for p in pages]

        async def send(chain):
            await webchat_event.WebChatMessageEvent._send("fixture", chain, "fixture")

        event = SimpleNamespace(send=send, chain_result=MessageChain)
        ingress = SimpleNamespace(
            adapter_id="webchat",
            delivery_route="webchat",
            conversation_id="fixture",
            conversation_kind=ref.kind,
            actor_id="actor",
            evidence=SimpleNamespace(event=event),
        )
        port = message_port.AstrBotMessagePort(
            None, command_current=lambda value: value is ingress
        )
        prepared = port.prepare_command(
            ingress,
            target,
            ports.RenderedMessage("原图分页", png_pages=pages),
            image_current=lambda: None,
        )
        received.clear()
        await prepared.dispatch()
        assert received == digests
        (work / (name + "-received.json")).write_text(json.dumps(received))


async def main(args):
    from build_local import worker_archive
    from sayu_build.environments import selected

    profile = json.loads((ROOT / "profiles/lock.json").read_bytes())["genshin"]
    runtime_dir = ROOT / ".sayu-local"
    exe, _ = selected(
        runtime_dir / "genshin",
        (ROOT / "profiles/genshin-requirements.txt").read_bytes(),
    )
    source = runtime_dir / "runtime" / f"GenshinUID-{profile['snapshot_sha256']}.zip"
    assert digest(source.read_bytes()) == profile["snapshot_sha256"]
    sys.path[:0] = [str(args.core.parent), str(ROOT / "packages")]
    with tempfile.TemporaryDirectory(
        prefix="sayu-long-card-", ignore_cleanup_errors=True
    ) as tmp:
        work = Path(tmp)
        font = work / "assets/fonts/NotoSansCJKsc-Regular.otf"
        font.parent.mkdir(parents=True)
        font.write_bytes(
            (
                args.font or args.core / "presentation" / font.relative_to(work)
            ).read_bytes()
        )
        (work / "worker.pyz").write_bytes(worker_archive(profile, offline=True))
        with ZipFile(source) as archive:
            archive.extractall(work / "plugins")
        env = private_env(work, tmpdir=True)
        subprocess.run(
            [exe, *current_command(), "--worker", str(work)],
            cwd=work,
            env=env,
            check=True,
            timeout=120,
        )
        report = {
            "worker_sha256": digest((work / "worker.pyz").read_bytes()),
            "plugin_sha256": profile["snapshot_sha256"],
            "font_sha256": digest(font.read_bytes()),
            "core_renderer_sha256": digest(
                (args.core / "presentation/layout_renderer.py").read_bytes()
            ),
            "core_message_port_sha256": digest(
                (args.core / "adapters/astrbot/message_port.py").read_bytes()
            ),
        }
        for name in ("rows", "help"):
            report[name] = await render_case(args.core, work, name)
        if args.native_help:
            native_digest = digest(args.native_help.read_bytes())
            assert report["help"]["input_sha256"] == native_digest
            report["native_help_sha256"] = native_digest
        if args.astrbot:
            report["webchat_source_sha256"] = digest(
                (
                    args.astrbot
                    / "astrbot/core/platform/sources/webchat/webchat_event.py"
                ).read_bytes()
            )
            subprocess.run(
                [
                    str(args.astrbot_python),
                    *current_command(),
                    "--webchat",
                    str(work),
                    "--astrbot",
                    str(args.astrbot),
                    "--core",
                    str(args.core),
                ],
                cwd=work,
                env=env,
                check=True,
                timeout=120,
            )
            for name in ("rows", "help"):
                report[name]["webchat_queue"] = json.loads(
                    (work / (name + "-received.json")).read_bytes()
                )
        args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


def run_case(parser):
    parser.paths("core", "font", required=False)
    parser.add_argument(
        "--native-help",
        type=Path,
        help="independent seed-41 native GenshinUID help JPEG",
    )
    parser.paths("astrbot", "astrbot-python", "output", "worker", "webchat", required=False)
    a = parser.parse_args()
    if a.worker:
        asyncio.run(worker_stage(a.worker))
    elif a.webchat:
        asyncio.run(webchat_stage(a.webchat, a.astrbot, a.core))
    else:
        a.core = a.core.resolve()
        if a.astrbot:
            a.astrbot = a.astrbot.resolve()
            a.astrbot_python = a.astrbot_python.resolve()
        asyncio.run(main(a))
