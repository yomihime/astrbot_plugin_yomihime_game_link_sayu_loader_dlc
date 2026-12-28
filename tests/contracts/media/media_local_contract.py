"""Offline comparisons for plugin image conversions, drawing and download sessions."""

import argparse
import asyncio
from base64 import b64decode, b64encode
from contextlib import AsyncExitStack, asynccontextmanager
from hashlib import sha256
from inspect import iscoroutinefunction, signature
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import COMMIT, REFERENCE, copy_reference
from contracts.support.native_contract import offline


ORIGIN = "https://fixture.invalid"


def pixels(image):
    return [image.mode, image.size, sha256(image.tobytes()).hexdigest()]


async def current_image_behavior(sample):
    from gsuid_core import segment
    from gsuid_core.logger import logger
    from gsuid_core.utils import error_reply
    from gsuid_core.utils.fonts.fonts import core_font
    from gsuid_core.utils.image import image_io, image_tools
    from gsuid_core.utils.resource_manager import RM, ResourceNotFoundError
    from PIL import ImageFont

    assert segment.logger is logger
    declarations = {callback.__name__: str(signature(callback)) for callback in (
        image_tools.draw_color_badge, image_tools.get_color_bg, image_tools.get_color_bg_sync,
        image_tools.draw_pic_with_ring, core_font,
    )}
    providers = ["google", " Vertex ", "google-cloud", "google-vertex", "anthropic", "google-vertex-ai", "other"]
    binary = [image_io.provider_prefers_binary_image(name) for name in providers]
    assert binary == [True] * 5 + [False, False]
    failures = []
    for method in (RM.peek, RM.get_raw, RM.get):
        try:
            if iscoroutinefunction(method):
                await method("img_1111222233334444")
            else:
                method("img_1111222233334444")
        except ResourceNotFoundError as exc:
            assert isinstance(exc, ValueError)
            failures.append([type(exc).__name__, str(exc)])
        else:
            raise AssertionError("nonexistent resource returned")
    assert error_reply.get_color_bg_sync is image_tools.get_color_bg_sync
    draw = error_reply.get_color_bg_sync
    off_loop = []
    loop_id = get_ident()

    def observe(*args, **kwargs):
        off_loop.append(get_ident() != loop_id)
        return draw(*args, **kwargs)

    with patch.object(error_reply, "get_color_bg_sync", observe):
        try:
            missing = sha256(await error_reply.get_error_img(404, force_image=True)).hexdigest()
        except RuntimeError as exc:
            # Pillow builds using RAQM can fail measuring a newline in
            # an unknown error code's multiline message.
            if "raqm_layout() failed" not in str(exc):
                raise
            missing = str(exc)
        message = await error_reply.get_error_img(400, force_image=True)
        default = await error_reply.draw_error_img()
    assert off_loop == [True] * 3
    hues = [pixels(await image_tools.shift_image_hue(sample, angle)) for angle in (33.25, -25.5, 359)]
    badge = pixels(image_tools.draw_color_badge("A", font=None))
    axes = []

    def invalid_axis(weight):
        axes.append(weight)
        raise OSError("unsupported axis")

    with patch.object(ImageFont, "truetype", return_value=SimpleNamespace(set_variation_by_axes=invalid_axis)):
        for weight in (70.0, 800.0):
            try:
                core_font(24, weight)
            except OSError as exc:
                assert str(exc) == "unsupported axis"
            else:
                raise AssertionError("font error suppressed")
    assert axes == [[150.0], [700.0]]
    return dict(declarations=declarations, binary=binary, missing=failures, hues=hues, badge=badge, axes=axes, punctuation=missing,
                errors=[sha256(data).hexdigest() for data in (message, default)])


async def images(folder, sample, raw):
    from gsuid_core.segment import MessageSegment
    from gsuid_core.utils.image.convert import convert_img, convert_img_sync
    from gsuid_core.utils.image import image_io, image_tools as tools

    path = folder / "local.png"
    path.write_bytes(raw)
    buffer = BytesIO()
    sample.convert("RGB").save(buffer, "JPEG")
    closed = BytesIO(raw)
    closed.close()
    encoded = b64encode(raw).decode()
    cases = [
        sample, sample.convert("P"), sample.convert("CMYK"), path, str(path), raw, BytesIO(raw),
        buffer, encoded, "prefix," + encoded, "base64://" + encoded, "bad base64!", "A", closed,
        "data:image/png;base64," + encoded, folder / "missing.png", None,
    ]
    conversions = [tools.image_to_base64(image=v) for v in cases]
    assert conversions[2] == conversions[12] == conversions[13] == ""
    assert conversions[3] == conversions[5] == conversions[9]
    normalized = [tools.normalize_image_to_url_or_data(v) for v in cases]
    frames = await tools.change_ev_image_to_bytes(img=[str(path), encoded, sample, raw, BytesIO(raw)])
    assert frames == [raw] * 5
    converted = []
    for value in (raw, path, str(path), sample):
        for as_uri in (True, False):
            result = await convert_img(img=value, is_base64=as_uri)
            assert result == convert_img_sync(img=value, is_base64=as_uri)
            converted.append([type(result).__name__, sha256(
                result.encode() if isinstance(result, str) else result
            ).hexdigest()])
    segments = [
        MessageSegment.image(path), MessageSegment.file(path, "sample.png"),
        MessageSegment.video(path), MessageSegment.record(path),
    ]
    for source in (memoryview(raw), bytearray(raw), "link://base64://" + encoded):
        assert image_io.decode_local_or_inline_image_bytes(source) == (raw, None)
    try:
        await tools.change_ev_image_to_bytes("base64://")
    except ValueError as exc:
        error = str(exc)
    else:
        raise AssertionError("empty inline payload should fail")
    drawings = [
        tools.tint_image(input_image=sample, color=(42, 62, 85)),
        tools.draw_color_badge(text="ABC"),
        tools.draw_color_badge("42", color="#114477", font=tools.core_font(18), font_color=(16, 202, 51)),
        await tools.draw_pic_with_ring(sample, size=37, bg_color=(15, 23, 97), is_ring=False),
    ]
    return dict(
        converted=converted, segments=[[item.type, item.data] for item in segments],
        conversions=conversions, normalized=normalized, error=error,
        drawings=[pixels(image) for image in drawings],
        signatures={fn.__name__: list(signature(fn).parameters) for fn in (
            tools.tint_image, tools.draw_color_badge, tools.image_to_base64,
        )},
    )


async def qr_images(folder):
    from gsuid_core.utils.cookie_manager.qrlogin import get_qrcode_base64

    values = []
    for adapter in ("onebot", "onebot_v12", "astrbot"):
        for index, payload in enumerate(("ABC", "插件二维码 " * 13)):
            path = folder / f"{adapter}-{index}.png"
            result = await get_qrcode_base64(url=payload, path=path, bot_id=adapter)
            if adapter == "onebot_v12":
                assert result.startswith("base64://")
                raw = b64decode(result[9:], validate=True)
            else:
                raw = result
            assert raw.startswith(b"\x89PNG")
            assert path.exists() == (adapter == "onebot")
            if path.exists():
                assert path.read_bytes() == raw
            values.append([adapter, type(result).__name__, sha256(raw).hexdigest()])
    return dict(values=values)


async def sessions(folder, raw, port):
    import aiohttp
    import httpx
    import httpx2
    from gsuid_core.utils.download_resource.download_file import download

    calls, results = [], []

    def respond(url):
        calls.append(str(url))
        return 404 if str(url).endswith("missing.png") else 200

    def transport(module, *, caller=False):
        def get(request):
            assert not (port and caller), "Loader used a caller's HTTP transport"
            return module.Response(respond(request.url), content=raw)

        return module.MockTransport(get)

    @asynccontextmanager
    async def aio_get(client, url):
        assert not port, "Loader used the caller's aiohttp transport"
        if client.closed:
            raise RuntimeError("Session is closed")

        async def read():
            return raw

        yield SimpleNamespace(status=respond(url), read=read)

    if port:
        port.transport = transport(httpx2)
    with patch.object(aiohttp.ClientSession, "get", aio_get):
        for index, client in enumerate((
            httpx2.AsyncClient(transport=transport(httpx2, caller=True), trust_env=False),
            httpx.AsyncClient(transport=transport(httpx, caller=True), trust_env=False),
            aiohttp.ClientSession(trust_env=False),
        )):
            name = f"download-{index}.png"
            opts = dict(path=folder, name=name, sess=client, tag="fixture")
            async with client:
                ok = await download(url=ORIGIN + "/fixture.png", **opts)
                missing = await download(url=ORIGIN + "/missing.png", **opts)
                assert (folder / name).read_bytes() == raw
                assert not (client.closed if index == 2 else client.is_closed)
            closed = await download(url=ORIGIN + "/closed.png", **opts)
            results.append([ok, missing, closed])
    assert results == [[200, 404, None]] * 3
    assert len(calls) == 6
    return dict(results=results, calls=calls)


def must_reject(callback):
    from port_errors import Unsupported

    try:
        callback()
    except Unsupported:
        return
    raise AssertionError("worker exceeded its image grant")


def check_bounds(sample, root):
    import sayu_compat
    from gsuid_core.utils.image import image_io, image_tools as tools

    outside = root.parent / "outside.png"
    must_reject(lambda: tools.image_to_base64(outside))
    must_reject(lambda: tools.normalize_image_to_url_or_data(str(outside)))
    # One decoded byte over the limit, still within the encoded length
    # allowance for a short data URI header. Never treat this as invalid input.
    must_reject(lambda: tools.image_to_base64(b64encode(bytes(8193)).decode()))
    view = memoryview(bytes(8196)).cast("I")
    must_reject(lambda: image_io.decode_local_or_inline_image_bytes(view))
    with patch.object(sayu_compat, "MAX_INPUT_IMAGE_BYTES", 8):
        must_reject(lambda: tools.image_to_base64(sample))
    with patch.object(sayu_compat, "MAX_INPUT_PIXELS", 2):
        must_reject(lambda: tools.tint_image(sample, (1, 2, 3)))
        must_reject(lambda: tools.draw_color_badge("ABC"))
    return tools


async def exercise(worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    sys.path.insert(0, str(worker or root))
    from PIL import Image

    async with AsyncExitStack() as stack:
        data = root / "private"
        data.mkdir()
        port = None
        if worker:
            from plugin_runtime import PluginRuntime
            import sayu_compat
            import game_profile

            with patch.object(game_profile, "PUBLIC_IMAGE_ORIGINS", (ORIGIN,)):
                port = sayu_compat.install("fixture", "", data, source_root=root)
            runtime = PluginRuntime(data)
            stack.push_async_callback(runtime.stop)
            with patch.object(sayu_compat, "MAX_INPUT_IMAGE_BYTES", 8192):
                runtime.install(root, "fixture")
        sample = Image.new("RGBA", (8, 12), (132, 61, 255, 153))
        sample.putpixel((3, 4), (0, 255, 127, 0))
        output = BytesIO()
        sample.save(output, "PNG")
        raw = output.getvalue()
        report = dict(images=await images(data, sample, raw), qr=await qr_images(data),
                      current=await current_image_behavior(sample),
                      sessions=await sessions(data, raw, port))
        if worker:
            tools = check_bounds(sample, root)
    if worker:
        must_reject(lambda: tools.tint_image(sample, (1, 2, 3)))
        must_reject(lambda: tools.draw_color_badge("ABC"))
        must_reject(lambda: tools.image_to_base64(sample))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--worker-sha256", required=True)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--side", choices=("native", "loader"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    worker = args.worker.resolve()
    digest = sha256(worker.read_bytes()).hexdigest()
    if digest != args.worker_sha256:
        parser.error("worker hash mismatch")
    if args.side:
        report = asyncio.run(exercise(worker if args.side == "loader" else None))
    else:
        report = dict(reference=COMMIT, worker_sha256=digest)
        with tempfile.TemporaryDirectory() as parent:
            for side, executable in (("native", sys.executable), ("loader", args.loader_python.resolve())):
                root = Path(parent) / side
                root.mkdir()
                if side == "native":
                    report.update(copy_reference(args.reference.resolve(), root))
                output = root / "report.json"
                subprocess.run([
                    executable, "-IB", "-X", "utf8", str(Path(__file__).resolve()), "--side", side,
                    "--worker", str(worker), "--worker-sha256", digest, "--output", str(output),
                ], cwd=root, check=True, timeout=120)
                report[side] = json.loads(output.read_bytes())
        for group, cases in report["native"].items():
            for name, expected in cases.items():
                assert report["loader"][group][name] == expected, (group, name)
        assert report["native"] == report["loader"]
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
