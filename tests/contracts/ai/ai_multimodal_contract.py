"""Exercise native and built local AI media adapters in separate offline processes."""

import asyncio
import base64
import importlib.util
import sys
from contextlib import asynccontextmanager, nullcontext
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from contracts.support.native_contract import offline


async def failure(op, expected):
    try:
        await op
    except expected as exc:
        assert type(exc) is expected
        return str(exc)
    raise AssertionError(f"missing {expected.__name__}")


async def video_model(video, data, uploaded):
    from openai import AsyncOpenAI
    from pydantic_ai.exceptions import UserError
    from pydantic_ai.messages import BinaryContent, UploadedFile, VideoUrl
    from pydantic_ai.providers.openai import OpenAIProvider

    cls = video.OpenAIChatModelWithVideo
    assert cls is video.OpenAIChatModelWithVideo
    binary = BinaryContent(data=data, media_type="video/mp4")
    foreign = UploadedFile(file_id="other", media_type="video/webm", provider_name="google")
    async with AsyncOpenAI(api_key="fixture", base_url="https://example.invalid/v1") as client:
        provider = OpenAIProvider(openai_client=client)
        model = cls("fixture", provider=provider)
        assert video.openai_files_client_from_model(model) is client
        parts = [await model._map_content_item(item) for item in (binary, uploaded)]
        error = await failure(model._map_content_item(foreign), UserError)
        url_model = cls("fixture", provider=provider, video_input_format="video_url",
                        video_fps=2, video_part_extra={"detail": "low"})
        for item in (binary, VideoUrl(url="https://example.invalid/video.mp4")):
            await url_model._map_user_prompt_content_item(item, parts)
        assert [p["type"] for p in parts] == ["file", "file", "video_url", "video_url"]
        return parts, error


async def messages(m, video, png, blob, runtime):
    from gsuid_core.ai_core.multimodal import inbound_prepare as inbound

    assert inbound.extract_model_support(["image", 1], "text") == ["image", "1"]
    config = dict(model=None, provider="openai", model_support=["image", "video"], task_level="high",
                  task_kind=None, openai_video_settings=("file", 12, "off"))
    ctx = inbound.InboundMediaContext(**config)
    if importlib.util.find_spec("pydantic_ai") is None:
        from port_errors import Unsupported

        await failure(m.video_bytes_to_openai_content(blob, "video/mp4", None), Unsupported)
        await failure(inbound.prepare_user_message(["text"], ctx, summarize_description=None), Unsupported)
        for op in (lambda: video.OpenAIChatModelWithVideo,
                   lambda: m.to_provider_image_content(png, "gemini"),
                   lambda: m.adapt_messages_images_for_model([], "vertex"),
                   lambda: m.image_bytes_to_provider_part(png, "image/png", "google")):
            try:
                op()
            except Unsupported:
                continue
            raise AssertionError("missing optional message SDK was silently ignored")
        return "sdk unavailable"

    from pydantic_ai.messages import (
        BinaryContent,
        ImageUrl,
        ModelRequest,
        ToolReturnPart,
        UploadedFile,
        UserPromptPart,
    )

    out = []
    for mime in ("video/quicktime", "video/webm", "application/binary"):
        item, how = await m.video_bytes_to_openai_content(blob, mime, None)
        assert isinstance(item, BinaryContent) and item.data == blob
        out.append((how, item.identifier, video.openai_chat_inline_video_part(item)))
    previous = UploadedFile(file_id="fixture", provider_name="openai", media_type="video/mp4",
                            vendor_metadata={"filename": "alt.mkv", "format": "video/x-matroska"})
    out.append(video.openai_chat_uploaded_video_part(previous))
    out.append(await video_model(video, blob, previous))
    uri = m.image_bytes_to_provider_part(png, "image/png")
    assert isinstance(uri, ImageUrl)
    for src in (png, bytearray(png), uri.url, "https://fixture.invalid/image"):
        parts, error = m.to_provider_image_content(src, "gemini")
        assert not error
        out.append([(type(p).__name__, p.url if isinstance(p, ImageUrl) else p.data_uri) for p in parts])
    request = ModelRequest(parts=[
        UserPromptPart(content=["probe", uri]), ToolReturnPart(tool_name="image", content=[uri, "done"]),
    ])
    binary, = m.adapt_messages_images_for_model([request], "gemini")
    restored, = m.adapt_messages_images_for_model([binary], "openai")
    assert request.parts[0].content[1] is uri and request.parts[1].content[0] is uri
    assert isinstance(binary.parts[0].content[1], BinaryContent)
    assert isinstance(binary.parts[1].content[0], BinaryContent)
    out.append((restored.parts[0].content[1].url, restored.parts[1].content[0].url))
    video_data = BinaryContent(data=blob, media_type="video/mp4")
    for provider in ("openai", "vertex"):
        ctx = inbound.InboundMediaContext(**dict(config, provider=provider))
        content = await inbound.prepare_user_message(["test", uri, video_data], ctx, summarize_description=None)
        assert isinstance(content, list) and len(content) == 3
        out.append([item if isinstance(item, str) else [type(item).__name__, getattr(item, "url", None)
                    or item.data_uri] for item in content])
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.multimodal.payload import prepare_media_payload
    from gsuid_core.models import Event

    def scope():
        if runtime:
            from service_settings import management_scope
            return management_scope(writable=True)
        return nullcontext()

    ev = Event(user_id="123", bot_id="test", bot_self_id="456", user_type="direct", msg_id="pic",
               image_list=[png, uri.url], image_id_list=["img_fixture"])
    with scope():
        lazy = ai_config.get_config("lazy_image_read").data
        ai_config.set_config("lazy_image_read", False)
    try:
        native, guard = await prepare_media_payload([(1, ev)], "one event")
        assert len(native) == 4 and not guard.any_hit
        out.append([item if isinstance(item, str) else getattr(item, "url", None) or item.data_uri for item in native])
    finally:
        with scope():
            ai_config.set_config("lazy_image_read", lazy)
    return out


class Addresses:
    """In-memory DNS results. No lookup is performed."""

    def __init__(self, ip):
        self.ip = ip
        self.calls = 0
        self.closed = False

    async def resolve(self, host, port, family):
        self.calls += 1
        return [{"host": self.ip, "port": port}]

    async def close(self):
        self.closed = True


async def urls(web):
    report = [web.DEFAULT_TIMEOUT, web.MAX_CONTENT_LENGTH]
    for url in (" https://example.invalid/path ", "https://[::ffff:127.0.0.1]/", "http://node.local./",
                "http://metadata/", "file:///fixture", "http:///test", "https://8.8.8.8/path"):
        try:
            report.append(web.validate_public_url_syntax(url))
        except ValueError as exc:
            report.append(str(exc))
    report.append(await web.validate_public_url_dns(" http://8.8.8.8/ "))
    report.append(await failure(web.validate_public_url_dns("http://localhost/"), ValueError))
    addresses = Addresses("8.8.8.8")
    resolver = web.PublicOnlyResolver(addresses)
    report.append(await failure(resolver.resolve("host.internal."), ValueError))
    assert not addresses.calls
    report.append(await resolver.resolve("fixture.invalid", 82))
    addresses.ip = "10.0.0.1"
    report.append(await failure(resolver.resolve("fixture.invalid"), ValueError))
    await resolver.close()
    assert addresses.calls == 2 and addresses.closed
    report.extend(web._normalize_fetch_provider(p) for p in ("reader", "direct", "unknown"))
    report.extend(web._looks_like_json_body(False, s) for s in ('{"a":1}', "[not JSON]", "<p>Hello</p>"))
    try:
        markdown = web._html_to_markdown(
            "<nav>a</nav><article><h1>Probe</h1><!--b--><p>Ok</p><script>skip</script></article>",
            "https://fixture.invalid/",
        )
    except ValueError as exc:
        from port_errors import Unsupported

        assert type(exc) is Unsupported and importlib.util.find_spec("markdownify") is None
        markdown = "sdk unavailable"
    return report, markdown


async def files(mcp, png, blob, frames):
    from gsuid_core.utils.resource_manager import RM

    plain = base64.b64encode(blob).decode()
    image = base64.b64encode(png).decode()
    report = []
    first = await mcp.save_binary_to_tempfile(blob, ".wav", "[fixture]")
    assert Path(first).read_bytes() == blob and Path(first).is_absolute()
    assert await mcp.prepare_source_for_mcp(first) == first
    assert await frames(f"{first}\n{first}") == [blob, blob]
    for raw in (first, f"data:audio/wav;base64,{plain}", plain):
        assert await mcp.parse_binary_result(raw, min_size=len(blob) - 1) == blob
    report.append(await failure(mcp.parse_binary_result(plain, min_size=len(blob)), RuntimeError))
    report.append(await failure(mcp.save_data_uri_to_tempfile("data:bad"), ValueError))
    mcp.cleanup_tempfile(first, "[fixture]")
    mcp.cleanup_tempfile(first)
    assert not Path(first).exists()
    handle = RM.register(png)
    for src in (f"data:audio/ogg;base64,{plain}", f"data:unknown/binary;base64,{plain}",
                f"base64://{image}", handle + ".png"):
        path = Path(await mcp.prepare_source_for_mcp(src))
        assert path.is_absolute()
        report.append([path.suffix, sha256(path.read_bytes()).hexdigest()])
        mcp.cleanup_tempfile(str(path))
    for src in ("base64://SGVsbG8=", "https://fixture.invalid/image", "img_0000000000000000", "unknown"):
        report.append(await mcp.prepare_source_for_mcp(src))
    return report


@asynccontextmanager
async def artifact_workspace(runtime):
    if runtime:
        from plugin_ai.planning import workspace
        from plugin_bindings import binding_scope
        from service_settings import management_scope

        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
        with binding_scope("123", "test", True, writable=True):
            yield workspace("root", "task")
        return

    from gsuid_core.ai_core.planning.models import AIAgentArtifact
    from gsuid_core.utils.database import base_models as db
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        maker = async_sessionmaker(engine, expire_on_commit=False)
        with db.core_db.override_for_test(engine), patch.object(db, "engine", engine), patch.object(db, "async_maker", maker):
            async with engine.begin() as conn:
                await conn.run_sync(AIAgentArtifact.__table__.create)
            yield Path.cwd() / "workspace"
    finally:
        await engine.dispose()


async def artifact(runtime, mcp, png):
    from gsuid_core.ai_core.planning.models import AIAgentArtifact

    async with artifact_workspace(runtime) as folder:
        folder.mkdir(parents=True)
        source = folder / "image.png"
        source.write_bytes(png)
        row = AIAgentArtifact(root_task_id="root", task_id="task", mime="image/png", payload_path=str(source))
        await AIAgentArtifact.batch_insert_data([row])
        path = Path(await mcp.prepare_source_for_mcp(row.id))
        assert path.is_absolute() and path != source
        result = (path.suffix, sha256(path.read_bytes()).hexdigest())
        mcp.cleanup_tempfile(str(path))
        assert source.read_bytes() == png
    if runtime:
        from plugin_bindings import binding_scope
        from port_errors import Unsupported

        await failure(mcp.prepare_source_for_mcp(row.id), Unsupported)
        with binding_scope("456", "test", True):
            assert await mcp.prepare_source_for_mcp(row.id) == row.id
    return result


async def payloads(png):
    from gsuid_core.ai_core.multimodal import animated_frames, payload
    from gsuid_core.models import Event
    from PIL import Image

    common = dict(user_id="123", bot_id="test", bot_self_id="456", user_type="direct", msg_id="msg")
    ev = Event(**common, image_id_list=["img_one", "img_two"], reply_image_id_list=["img_two"], audio_id="aud")
    assert payload.has_model_visible_content(ev)
    assert not payload.has_model_visible_content(Event(**common))
    content, flags = await payload.prepare_media_payload([(1, ev), (3, ev)], "text [图片 img_one]")
    assert not flags.any_hit and len(content) == 3
    video = Event(**common, video_id_list=["vid_1"])
    report = [
        content, await failure(payload.prepare_media_payload([(1, video)], "text"), ValueError),
        await failure(payload.fetch_video_bytes("unknown"), RuntimeError),
        await payload.materialize_image_url("base64://" + base64.b64encode(png).decode()),
        animated_frames.sheet_plan(31), animated_frames.sample_indices(31, 5),
    ]
    data, mime = await payload.fetch_video_bytes("data:video/WEBM;base64,QQ==")
    assert data == b"A" and mime == "video/webm"
    assert animated_frames.render_animation_sheets(png) is None
    assert animated_frames.render_animation_sheets(b"invalid") is None
    for ext, count in (("GIF", 4), ("PNG", 6), ("WEBP", 11)):
        frames = [Image.new("RGB", (12, 10), (i * 20, 55, 121)) for i in range(count)]
        output = BytesIO()
        frames[0].save(output, format=ext, save_all=True, append_images=frames[1:], duration=80, loop=0)
        sheets = animated_frames.render_animation_sheets(output.getvalue())
        assert sheets is not None and len(sheets.images) == (1 if count <= 9 else 2)
        report.append([sheets.note, [sha256(item).hexdigest() for item in sheets.images]])
    return report


async def reload_during_io(runtime, mcp):
    """Resume real reads and writes after a second worker owns the same profile."""
    import sayu_compat
    from plugin_ai import multimodal as plugin_ai_multimodal
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported

    existing = await mcp.save_binary_to_tempfile(b"first", ".old")
    both_started, release = asyncio.Event(), asyncio.Event()
    settle = plugin_ai_multimodal.settle_thread
    opened = set()

    async def delay(operation, *args):
        value = await settle(operation, *args)
        opened.add(operation.__name__)
        if opened == {"read", "write"}:
            both_started.set()
        await release.wait()
        return value

    data, source = Path.cwd() / "data", Path.cwd() / "plugins"
    replacement = None
    try:
        with patch.object(plugin_ai_multimodal, "settle_thread", delay):
            pending = [
                asyncio.create_task(mcp.parse_binary_result(existing)),
                asyncio.create_task(mcp.save_binary_to_tempfile(b"before stop", ".old")),
            ]
            try:
                await asyncio.wait_for(both_started.wait(), timeout=10)
                await runtime.stop()
                sayu_compat.install("MultimodalProbe", "", data, source_root=source)
                replacement = PluginRuntime(data)
                replacement.install(source, "MultimodalProbe")
            finally:
                release.set()
        from gsuid_core.ai_core import mcp as current
        fresh = await current.save_binary_to_tempfile(b"new", ".new")
        for task in pending:
            await failure(task, Unsupported)
        assert not list(Path(existing).parent.glob("*.old"))
        assert await current.parse_binary_result(fresh) == b"new"
        current.cleanup_tempfile(fresh)
    finally:
        if replacement:
            await replacement.stop()


async def loader_checks(runtime, mcp, m, video, web):
    from gsuid_core.ai_core.multimodal import payload
    from gsuid_core.utils.resource_manager import RM
    from plugin_bindings import binding_scope
    from port_errors import Unsupported

    await failure(payload.fetch_video_bytes("https://fixture.invalid/clip"), Unsupported)
    await failure(payload.materialize_image_url("https://fixture.invalid/image"), Unsupported)
    await failure(mcp.prepare_source_for_mcp(RM.register("https://fixture.invalid/image")), Unsupported)
    await failure(mcp.save_binary_to_tempfile(b"test", "/../bad"), Unsupported)
    await failure(m.extract_frames_ffmpeg(b""), Unsupported)
    await failure(m.video_bytes_to_openai_content(b"test", "video/mp4", object(), allow_inline=False), Unsupported)
    await failure(video.upload_openai_video_file(object(), b"", "video/mp4", "demo"), Unsupported)
    await failure(m.upload_media_for_task(b"", "video/webm", config_full_name="gemini++fixture"), Unsupported)
    await failure(m.upload_media_to_gemini(b"", "video/webm", "synthetic"), Unsupported)
    import game_profile
    if game_profile.OFFLINE or getattr(game_profile, "PUBLIC_RESOURCES_ONLY", False):
        await failure(web.validate_public_url_dns("https://fixture.invalid/"), Unsupported)
        default = web.PublicOnlyResolver()
        await failure(default.resolve("fixture.invalid"), Unsupported)
        await default.close()

    plugin = Path.cwd() / "plugins" / "MultimodalProbe" / "source.ogg"
    plugin.write_bytes(b"source")
    assert await mcp.parse_binary_result(str(plugin)) == b"source"
    foreign = Path.cwd() / "other.ogg"
    foreign.write_bytes(b"foreign")
    with binding_scope("123", "test", True):
        managed = await mcp.save_binary_to_tempfile(b"private", ".ogg")
    with binding_scope("456", "test", True):
        for value in (managed, str(foreign)):
            await failure(mcp.parse_binary_result(value), Unsupported)
            await failure(mcp.prepare_source_for_mcp(value), Unsupported)
        for value in (managed, str(foreign), str(plugin)):
            try:
                mcp.cleanup_tempfile(value)
            except Unsupported:
                continue
            raise AssertionError("cross-owner or foreign deletion succeeded")
    assert foreign.read_bytes() == b"foreign" and plugin.read_bytes() == b"source"
    assert Path(managed).read_bytes() == b"private"
    replaced = Path(await mcp.save_binary_to_tempfile(b"owned", ".bin"))
    foreign.replace(replaced)
    await failure(mcp.parse_binary_result(str(replaced)), Unsupported)
    await reload_during_io(runtime, mcp)
    assert replaced.read_bytes() == b"foreign"
    assert not Path(managed).exists()
    await failure(mcp.save_binary_to_tempfile(b"test", ".ogg"), Unsupported)
    await failure(mcp.parse_binary_result("data:audio/ogg;base64,QQ=="), Unsupported)
    await failure(m.extract_document_content(b"test", "file.txt"), Unsupported)


async def check_multimodal(runtime):
    from gsuid_core.ai_core import mcp
    from gsuid_core.ai_core import multimodal as m
    from gsuid_core.ai_core import web_fetch as web
    from gsuid_core.ai_core.gate import AIDisabledError, is_ai_enabled
    from gsuid_core.ai_core.multimodal import openai_files as video
    from gsuid_core.ai_core.multimodal.frame_extract import DEFAULT_MAX_FRAMES
    from gsuid_core.ai_core.multimodal.video import _parse_frames_result as frames
    from PIL import Image

    png = BytesIO()
    Image.new("RGB", (3, 2), "#113355").save(png, format="PNG")
    blob = bytes(range(120))
    assert not is_ai_enabled()
    if runtime:
        for module in (m, mcp, web):
            for name in module.__all__:
                getattr(module, name)
    assert m.video_bytes_to_openai_content is video.video_bytes_to_openai_content
    assert video.openai_files_client_from_model(None) is None
    assert await frames('["YQ==", {"data": "Yg=="}]') == [b"a", b"b"]
    report = {
        "exports": [module.__all__ for module in (m, mcp, web)],
        "payloads": await payloads(png.getvalue()),
        "limits": [video.INLINE_VIDEO_MAX_BYTES, DEFAULT_MAX_FRAMES],
        "providers": [m.provider_prefers_binary_image(k) for k in ("gemini", "vertex", "openai", "Google", None)],
        "messages": await messages(m, video, png.getvalue(), blob, runtime),
        "video": [
            await m.video_bytes_to_openai_content(blob, "video/mp4", None, allow_inline=False),
            await m.video_bytes_to_openai_content(bytes(video.INLINE_VIDEO_MAX_BYTES + 1), "video/mp4", None),
            video.openai_chat_video_url_part("https://fixture.invalid/clip", fps=2, extra={"video_url": {"x": 2}}),
        ],
        "document": [await m.extract_document_content("中文".encode(enc), name)
                     for enc, name in (("utf8", "a.MD"), ("gbk", "b.txt"), ("utf8", "a.csv"))],
        "errors": [
            await failure(mcp.call_mcp_tool_checked("fixture - demo", {}, "probe"), AIDisabledError),
            await failure(web.fetch_webpage_as_markdown("https://fixture.invalid/"), AIDisabledError),
            await failure(m.extract_document_content(blob, "x.unknown"), ValueError),
            await failure(m.extract_document_content(blob, "x.pdf"), RuntimeError),
            await failure(m.transcribe_audio(blob), RuntimeError),
            await failure(m.extract_video_frames(blob), RuntimeError),
            await failure(m.understand_video(blob), RuntimeError),
            await failure(m.upload_media_for_task(blob, "video/mp4", config_full_name="openai++fixture"), ValueError),
            await failure(frames("[]"), RuntimeError),
        ],
        "mcp": await files(mcp, png.getvalue(), blob, frames),
        "artifact": await artifact(runtime, mcp, png.getvalue()),
    }
    report["urls"], report["markdown"] = await urls(web)
    if runtime:
        await loader_checks(runtime, mcp, m, video, web)
    return report


OPTIONAL_DEPENDENCIES = {
    "messages": ("pydantic_ai", "sdk unavailable"),
    "markdown": ("markdownify", "sdk unavailable"),
}


async def exercise(side, worker):
    sys.addaudithook(offline)

    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        return await check_multimodal(None)
    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_runtime import PluginRuntime

    data, source = Path.cwd() / "data", Path.cwd() / "plugins"
    (source / "MultimodalProbe").mkdir(parents=True)
    (source / "MultimodalProbe/__init__.py").touch()
    sayu_compat.install("MultimodalProbe", "", data, source_root=source)
    runtime = PluginRuntime(data)
    runtime.install(source, "MultimodalProbe")
    try:
        return await check_multimodal(runtime)
    finally:
        await runtime.stop()
