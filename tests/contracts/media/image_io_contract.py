"""Compare pinned GsCore in-memory image references with a supplied worker.

Run using the reference interpreter with --worker FILE --worker-sha256 SHA
--worker-python PYTHON --output FILE. No remote, file-reference, provider or
AI service is used. Negative budget cases are checked only on the worker.
"""

import argparse
import base64
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.support.native_contract import REFERENCE_COMMIT, copy_reference, offline  # noqa: E402


def observe(api):
    from PIL import Image

    results = {}

    def record(name, operation):
        try:
            value = operation()
        except (ValueError, TypeError, AttributeError, OSError) as exc:
            value = {"error": type(exc).__name__, "detail": str(exc)}
        results[name] = value

    for name, raw in {
        "empty": b"",
        "short": b"BM",
        "png": b"\x89PNG\r\n\x1a\n",
        "jpeg": b"\xff\xd8\xff",
        "gif87": b"GIF87a",
        "gif89": b"GIF89a",
        "webp": b"RIFF----WEBP",
        "bmp": b"BMx",
        "vector": b'<?xml version="1.0"?><svg>',
        "invalid": b"RIFF1WEBP",
    }.items():
        record(
            "sniff/" + name,
            lambda: [
                api.sniff_image_mime(raw),
                api.sniff_image_mime(raw, allow_svg=True),
            ],
        )
    for s in (
        " A.JPG?x#y",
        "path.png#file.gif",
        "a.apng",
        "plain",
        "a.jpeg",
        "b.svg",
        "c.bmp",
        "e.webp",
        "f.gif",
    ):
        record(
            "extension/" + s,
            lambda: api.guess_image_mime_from_name(s, default="unspecified"),
        )
    for s in (" link:// https://image.invalid ", "url://a", " link://link://b ", ""):
        record("unwrap/" + s, lambda: api.unwrap_image_url(s))
    for s in (
        "",
        "AA==",
        "base64://",
        "base64://AA==",
        "base64://CC!! Q=",
        "base64://a",
        "base64://é",
        "data:image/png",
        "data:image/x,",
        "data:image/png;BASE64,",
        "data:image/gif,x",
        "data:image/JPEG;base64, YUs= ",
        "link://https://image.invalid/1",
    ):

        def decoded():
            data, error = api.decode_data_or_base64_uri(s)
            convenience = api.bytes_from_inline_image_ref(s)
            return [
                None if data is None else data.hex(),
                error,
                None if convenience is None else convenience.hex(),
            ]

        record("inline/" + s, decoded)
    record("bad-input", lambda: api.decode_data_or_base64_uri(None))

    def encode(img):
        data, mime = api.encode_pil_image(img)
        with Image.open(BytesIO(data)) as saved:
            frames = []
            for i in range(getattr(saved, "n_frames", 1)):
                saved.seek(i)
                frames.append(sha256(saved.convert("RGBA").tobytes()).hexdigest())
            return dict(
                bytes=sha256(data).hexdigest(),
                mime=mime,
                size=saved.size,
                frames=frames,
                cursor=img.tell(),
            )

    for mode in ("1", "P", "L", "LA", "RGB", "RGBA", "CMYK", "I"):
        with Image.new(mode, (13, 17)) as img:
            record("encode/" + mode, lambda: encode(img))
    for fmt in ("GIF", "WEBP", "PNG", "JPEG"):
        frame = Image.new("RGB", (19, 23), "red")
        buf = BytesIO()
        if fmt == "JPEG":
            frame.save(buf, format=fmt)
        else:
            frame.save(
                buf,
                format=fmt,
                save_all=True,
                append_images=[
                    Image.new("RGB", frame.size, c) for c in ("lime", "blue")
                ],
                duration=100,
                loop=0,
            )
        with Image.open(BytesIO(buf.getvalue())) as img:
            if fmt != "JPEG":
                img.seek(2)
            record("opened/" + fmt, lambda: encode(img))
    closed = Image.new("RGB", (2, 2))
    closed.close()
    record("closed", lambda: encode(closed))
    for fmt in ("GIF", "WEBP", "PNG", "JPEG"):
        result = results["opened/" + fmt]
        assert result["cursor"] == 0
        assert len(set(result["frames"])) == (1 if fmt == "JPEG" else 3)
    return results


def guard_checks(api):
    from unittest.mock import patch
    from PIL import Image
    from port_errors import Unsupported
    import sayu_compat
    import plugin_image_io

    names = []

    def rejected(label, operation):
        try:
            operation()
        except Unsupported:
            names.append(label)
        else:
            raise AssertionError(label)

    with patch.object(sayu_compat, "MAX_INPUT_IMAGE_BYTES", 16):
        rejected(
            "encoded-output", lambda: api.encode_pil_image(Image.new("RGBA", (8, 8)))
        )
        rejected(
            "decoded-bytes",
            lambda: api.decode_data_or_base64_uri(
                "base64://" + base64.b64encode(bytes(17)).decode()
            ),
        )
        rejected(
            "serialized-reference",
            lambda: api.bytes_from_inline_image_ref("base64://" + "A" * 400),
        )
    frames = [Image.new("RGB", (8, 8), color) for color in ("red", "green", "blue")]
    buf = BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:])
    with Image.open(BytesIO(buf.getvalue())) as img:
        with patch.object(sayu_compat, "MAX_INPUT_PIXELS", 64):
            rejected("cumulative-animation-pixels", lambda: api.encode_pil_image(img))
        assert img.tell() == 0
        with patch.object(plugin_image_io, "_MAX_FRAMES", 2):
            rejected("frame-limit", lambda: api.encode_pil_image(img))
        assert img.tell() == 0
    return names


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reference", type=Path, default=ROOT / ".sayu-local/reference"
    )
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--worker-sha256", required=True)
    parser.add_argument("--worker-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--child", choices=("native", "worker"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    archive = args.worker.resolve()
    assert sha256(archive.read_bytes()).hexdigest() == args.worker_sha256
    if args.child:
        sys.addaudithook(offline)
        if args.child == "native":
            sys.path.insert(0, str(Path.cwd()))
        else:
            sys.path.insert(0, str(archive))
            from sayu_compat import install

            install("image_fixture", "", Path.cwd(), source_root=Path.cwd())
        from gsuid_core.utils.image import image_io

        facts = observe(image_io)
        result = dict(observations=facts)
        if args.child == "worker":
            result["budget_rejections"] = guard_checks(image_io)
    else:
        result = dict(reference=REFERENCE_COMMIT, worker=args.worker_sha256)
        with TemporaryDirectory(dir=args.output.resolve().parent) as folder:
            root = Path(folder)
            for side, exe in (
                ("native", sys.executable),
                ("worker", args.worker_python.resolve()),
            ):
                wd = root / side
                wd.mkdir()
                if side == "native":
                    result["verified_sources"] = copy_reference(
                        args.reference.resolve(), wd
                    )
                out = root / (side + ".json")
                subprocess.run(
                    [
                        exe,
                        "-IB",
                        "-X",
                        "utf8",
                        __file__,
                        "--child",
                        side,
                        "--worker",
                        archive,
                        "--worker-sha256",
                        args.worker_sha256,
                        "--output",
                        out,
                    ],
                    cwd=wd,
                    timeout=90,
                    check=True,
                )
                result[side] = json.loads(out.read_bytes())
        expected = result["native"]["observations"]
        observed = result["worker"]["observations"]
        result["differences"] = [
            k
            for k in expected.keys() | observed.keys()
            if expected.get(k) != observed.get(k)
        ]
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False), "utf8")
    if result.get("differences"):
        raise SystemExit("image reference differences: " + str(result["differences"]))


if __name__ == "__main__":
    main()
