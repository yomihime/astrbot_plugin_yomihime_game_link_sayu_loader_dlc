"""Compare GsCore upload clients and remote image conversion with no network I/O."""

import argparse
import asyncio
from contextlib import asynccontextmanager, nullcontext
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import COMMIT, REFERENCE, copy_reference
from contracts.support.native_contract import offline


CUSTOM_URL = "https://fixture.invalid/post"
STORE = "https://store.invalid/objects"
LINK = "https://fixture.invalid/result.png"
GRANTS = [
    dict(provider="custom", endpoint=CUSTOM_URL, operations=["upload"]),
    dict(provider="smms", endpoint="https://sm.ms/api/v2", operations=["upload", "delete"]),
    dict(provider="s3", endpoint=STORE, bucket="fixture", operations=["upload", "delete"]),
]


def configure(root):
    values = {
        "EnablePicSrv": True, "PicUploader": "custom", "AutoDelete": True,
        "custom_url": CUSTOM_URL, "custom_header": '{"X-Example": "example"}',
        "smms_token": "fixture", "s3_endpoint": STORE, "s3_bucket": "fixture",
        "s3_access_key": "fixture", "s3_secret_key": "example", "s3_region": "us-east-1",
    }
    folder = root / "configs"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "pic_upload_config.json").write_text(json.dumps({
        key: {"type": "GsBoolConfig" if type(val) is bool else "GsStrConfig",
              "title": key, "desc": "", "data": val} for key, val in values.items()
    }), "utf8")


class Wire:
    """Stop both real clients at aiohttp, after SDK signing, before DNS."""

    def __init__(self, loader):
        self.loader = loader
        self.calls = []
        self.reply = None
        self.status = 200

    def request(self, method, *, url, data=None, headers=None, **options):
        if self.loader:
            assert options["allow_redirects"] is False and options.get("proxy") is None
        if method in ("PUT", "DELETE"):
            assert str(url).startswith(STORE + "/fixture/")
            assert "Authorization" in headers
            self.calls.append([method, str(url), data.read().hex() if data is not None else None])
            return self.sdk_response(url)
        assert options["timeout"].total == 300
        fields = {key: sha256(value).hexdigest() for key, value in (data or {}).items()}
        self.calls.append([method, url, sorted(headers), fields])
        return self.http_response()

    async def sdk_response(self, url):
        async def read():
            return b""

        return SimpleNamespace(url=url, status=self.status, headers={}, raw_headers=(), read=read)

    @asynccontextmanager
    async def http_response(self):
        raw = json.dumps(self.reply).encode()

        async def chunks(size):
            yield raw[:3]
            yield raw[3:]

        async def parse():
            return json.loads(raw)

        yield SimpleNamespace(
            content=SimpleNamespace(iter_chunked=chunks), status=self.status, json=parse,
            content_type="application/json", charset="utf-8",
        )


async def check_read_only(runtime, wire, payload):
    import game_profile
    from gscore_sdk import meta_service
    from gsuid_core import segment
    from gsuid_core.utils.upload import _scope
    from plugin_service_reads import serve_read
    from port_errors import Unsupported
    from service_settings import management_scope

    service = _scope.require()

    @meta_service("Fixture", "read")
    async def handler():
        with management_scope():
            denied = TestCase().assertRaises
            with denied(Unsupported):
                await segment._image_to_remote_url(payload)
            with denied(Unsupported):
                await service.http("custom", CUSTOM_URL, segment.pclient.header, BytesIO(payload))
        return True

    with patch.object(game_profile, "SERVICE_EXPORTS", {"lookup": ("Fixture", "read")}):
        assert await serve_read(runtime.sdk.supervisor, {
            "op": "service_read", "capability_id": "lookup", "actor_id": "example",
            "adapter_id": "local", "payload": {},
        }) == {"service_result": True}
    assert not wire.calls


async def exercise(worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    configure(root / ("resources" if worker else "data"))
    sys.path.insert(0, str(worker or root))
    import aiohttp
    from PIL import Image

    if worker:
        import game_profile
        import sayu_compat
        from plugin_runtime import PluginRuntime
        from plugin_upload_transport import create_upload_service
        from service_settings import management_scope

        # The frozen package is read-only. Only this isolated process has a
        # synthetic profile and it cannot open network sockets.
        game_profile.OFFLINE = game_profile.PUBLIC_RESOURCES_ONLY = False
        game_profile.UPLOAD_GRANTS = GRANTS
        source = root / "source"
        (source / "Fixture").mkdir(parents=True)
        (source / "Fixture/__init__.py").touch()
        sayu_compat.install("Fixture", "fx", root, source_root=source, runtime_mode="package")
        runtime = PluginRuntime(root, upload_service=create_upload_service(GRANTS))
        runtime.install(source, "Fixture")
    from gsuid_core import segment
    from gsuid_core.utils.plugins_config.gs_config import pic_upload_config
    from gsuid_core.utils.upload import custom

    def select(name):
        with management_scope(writable=True) if worker else nullcontext():
            pic_upload_config.set_config("PicUploader", name)

    original_sleep = asyncio.sleep
    waits = []
    wire = Wire(bool(worker))

    async def sleep(delay, *args, **kwargs):
        if delay == 30:
            waits.append(delay)
            return
        return await original_sleep(delay, *args, **kwargs)

    results = {}
    try:
        with patch.object(aiohttp.ClientSession, "request", wire.request), patch.object(asyncio, "sleep", sleep):
            assert segment.CUSTOM is custom.CUSTOM
            assert not hasattr(segment, "S3") and not hasattr(segment, "SMMS")
            assert isinstance(segment.pclient, custom.CUSTOM)
            assert custom.CUSTOM({"X-Example": "example"}).header == segment.pclient.header
            try:
                custom.CUSTOM("{")
            except json.JSONDecodeError:
                results["bad_header"] = True
            else:
                raise AssertionError("accepted invalid custom header")
            payload = BytesIO()
            Image.new("RGB", (7, 9)).save(payload, format="PNG")
            if worker:
                await check_read_only(runtime, wire, payload.getvalue())
            for case, reply in (("remote", [{"image_info_array": {"url": LINK}}]), ("fallback", [])):
                wire.reply = reply
                uri = segment.MessageSegment.image(payload.getvalue()).data
                # A failed upload preserves the original non-canonical Base64
                # payload. A successful upload accepts a typed memory view.
                uri = uri[:12] + " " + uri[12:]
                parts = await segment._image_to_remote_url(memoryview(payload.getvalue()) if reply else uri)
                results[case] = [[part.type, part.data] for part in parts]
                assert results[case][0][1] == ("link://" + LINK if reply else uri)
                assert results[case][1] == ["image_size", (7, 9)]
                await original_sleep(0)
            select("smms")
            from gsuid_core.utils.upload import smms

            client = smms.SMMS()
            for name, reply in (
                ("repeat_images", dict(success=False, code="image_repeated", images=LINK, url="other")),
                ("repeat_url", dict(success=False, code="image_repeated", url=LINK)),
                ("repeat_missing", dict(success=False, code="image_repeated")),
                ("failed", dict(success=False)),
                ("invalid", {}),
                ("success", dict(success=True, data=dict(hash="sample", url=LINK))),
            ):
                wire.reply = reply
                stream = BytesIO(b"abcdef")
                stream.seek(2)
                try:
                    results[name] = await client.upload("example.png", stream)
                except KeyError as error:
                    results[name] = [type(error).__name__, error.args[0]]
                assert stream.tell() == 2
                await original_sleep(0)
            assert [results[name] for name in ("success", "repeat_images", "repeat_url")] == [LINK] * 3
            assert results["invalid"] == ["KeyError", "success"]
            select("s3")
            from gsuid_core.utils.upload import s3

            client = s3.S3()
            stream = BytesIO(b"abcdef")
            stream.seek(2)
            url = await client.upload("a b/image.png", stream)
            assert "?" in url
            results["s3"] = [client.bucket_id, client.temp, url.partition("?")[0], stream.tell()]
            await original_sleep(0)
            assert [row[0] for row in wire.calls[-3:]] == ["GET", "PUT", "DELETE"]
            assert waits == [30, 30]
            results["calls"], results["waits"] = wire.calls.copy(), waits
            if worker:
                from port_errors import Unsupported

                wire.status = 307
                before = len(wire.calls)
                try:
                    await client.upload("redirect.png", BytesIO(b"abc"))
                except Unsupported:
                    assert len(wire.calls) == before + 1
                else:
                    raise AssertionError("accepted S3 redirect")
    finally:
        if worker:
            await runtime.stop()
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--worker-sha256", required=True)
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
            for side in ("native", "loader"):
                root = Path(parent) / side
                root.mkdir()
                if side == "native":
                    report.update(copy_reference(args.reference.resolve(), root))
                output = root / "report.json"
                env = dict(os.environ, AWS_EC2_METADATA_DISABLED="true",
                           AWS_CONFIG_FILE=str(root / "empty-config"),
                           AWS_SHARED_CREDENTIALS_FILE=str(root / "empty-credentials"),
                           AWS_DEFAULT_REGION="us-east-1")
                subprocess.run([
                    sys.executable, "-IB", "-X", "utf8", str(Path(__file__).resolve()), "--side", side,
                    "--worker", str(worker), "--worker-sha256", digest, "--output", str(output),
                ], env=env, cwd=root, check=True, timeout=120)
                report[side] = json.loads(output.read_bytes())
        if report["loader"] != report["native"]:
            for name, expected in report["native"].items():
                if expected != report["loader"][name]:
                    raise AssertionError((name, expected, report["loader"][name]))
            raise AssertionError("extra Loader observation")
    args.output.write_text(json.dumps(report, indent=2), "utf8")


if __name__ == "__main__":
    main()
