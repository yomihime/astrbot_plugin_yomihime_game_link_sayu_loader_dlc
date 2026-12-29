"""Exercise the real upload policy with in-memory aiohttp responses only."""

import asyncio
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import plugin_upload_transport as transport
from plugin_uploads import bind_uploads
from port_errors import Unsupported
import sayu_compat
from service_settings import management_scope


ROOT = Path(__file__).resolve().parents[1]
CUSTOM = dict(provider="custom", endpoint="https://fixture.invalid/store", operations=["upload"])
SMMS = dict(provider="smms", endpoint="https://sm.ms/api/v2", operations=["upload", "delete"])
S3 = dict(provider="s3", endpoint="https://store.invalid", operations=["upload", "delete"], bucket="fixture")


class UploadPolicy(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [*sys.path, str(ROOT / "packages/sayu_loader/sayu")]))
        self.profile = SimpleNamespace(
            OFFLINE=False, PUBLIC_RESOURCES_ONLY=False, UPLOAD_GRANTS=[CUSTOM, S3, SMMS], RUNTIME_MODE="package"
        )
        previous = sys.modules.get("game_profile")
        sys.modules["game_profile"] = self.profile
        if previous is None:
            self.addCleanup(sys.modules.pop, "game_profile", None)
        else:
            self.addCleanup(sys.modules.__setitem__, "game_profile", previous)
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        (self.root / "source/Fixture").mkdir(parents=True)
        (self.root / "source/Fixture/__init__.py").touch()
        self.wire = self.enterContext(patch.object(
            aiohttp.ClientSession, "request", side_effect=AssertionError("unexpected HTTP request")
        ))
        self.install()

    def install(self):
        sayu_compat.install("Fixture", "fx", self.root / "data", source_root=self.root / "source")
        from gsuid_core import segment

        self.api = segment

    def configure(self, **values):
        with management_scope(writable=True):
            for key, value in values.items():
                self.api.pic_upload_config.set_config(key, value)

    def bind(self, provider, *, auto=False, **extra):
        values = {
            "EnablePicSrv": True, "PicUploader": provider, "AutoDelete": auto,
            "custom_url": CUSTOM["endpoint"], "custom_header": '{"X-Test":"ok"}',
            "smms_token": "fixture", "s3_endpoint": S3["endpoint"], "s3_bucket": "fixture",
            "s3_access_key": "fixture", "s3_secret_key": "example",
        }
        self.configure(**(values | extra))
        self.install()
        self.scope = bind_uploads(transport.create_upload_service(self.profile.UPLOAD_GRANTS))
        self.addAsyncCleanup(self.scope.close)
        return self.api.pclient

    def respond(self, body, status=200):
        @asynccontextmanager
        async def result(method, **options):
            self.assertIs(options["allow_redirects"], False)
            self.assertEqual(options["timeout"].total, 300)

            async def chunks(size):
                yield body

            yield SimpleNamespace(
                content=SimpleNamespace(iter_chunked=chunks), status=status,
                content_type="application/json", charset="utf-8",
            )

        self.wire.side_effect = result

    async def test_selected_class_is_generation_local_and_does_not_authorize_uploads(self):
        names = {"smms": "SMMS", "custom": "CUSTOM", "s3": "S3"}
        for provider in (*names, "local"):
            self.configure(EnablePicSrv=True, PicUploader=provider, custom_header="{}")
            self.install()
            expected = {names[provider]} if provider in names else set()
            self.assertEqual(set(names.values()).intersection(dir(self.api)), expected)
            if provider in names:
                client = getattr(self.api, names[provider])()
                with self.assertRaises(Unsupported):
                    await client.upload("sample.jpg", BytesIO())
        self.wire.assert_not_called()

    def test_invalid_grants(self):
        validate = transport.validate_grants
        self.assertEqual(validate([CUSTOM, SMMS, S3]), [CUSTOM, SMMS, S3])
        for grant in (
            dict(CUSTOM, endpoint="http://fixture.invalid"), dict(CUSTOM, endpoint="https://127.0.0.1"),
            dict(CUSTOM, endpoint="https://name@fixture.invalid"), dict(CUSTOM, endpoint="https://a.b/?q"),
            dict(CUSTOM, endpoint="https://a.b/../c"), dict(CUSTOM, operations=["delete"]),
            dict(SMMS, endpoint="https://other.invalid"), dict(SMMS, token="example"),
            dict(S3, bucket="../"), dict(S3, operations=["upload", "other"]), dict(S3, operations="upload"),
        ):
            with self.subTest(grant=grant), self.assertRaises(ValueError):
                validate([grant])
        with self.assertRaises(ValueError):
            validate([SMMS, SMMS])

    async def test_absent_offline_or_revoked_grants_do_not_open_clients(self):
        for flag in ("OFFLINE", "PUBLIC_RESOURCES_ONLY"):
            with patch.object(self.profile, flag, True):
                self.assertIsNone(transport.create_upload_service([CUSTOM]))
        self.assertIsNone(transport.create_upload_service([]))
        client = self.bind("custom")
        for name, value in (("OFFLINE", True), ("PUBLIC_RESOURCES_ONLY", True), ("UPLOAD_GRANTS", [])):
            with patch.object(self.profile, name, value), self.assertRaises(Unsupported):
                await client.upload("a", BytesIO())
        self.install()
        with self.assertRaises(Unsupported):
            await client.upload("a", BytesIO())
        from gsuid_core.utils.upload import custom, s3, smms

        for other in (custom.CUSTOM(), s3.S3(), smms.SMMS()):
            with self.assertRaises(Unsupported):
                await other.upload("b", BytesIO())
        self.wire.assert_not_called()

    async def test_provider_header_endpoint_and_payload_are_checked(self):
        client = self.bind("custom")
        from gsuid_core.utils.upload import custom, smms

        for other in (custom.CUSTOM({}), smms.SMMS(), custom.CUSTOM('{"Host":"other.invalid"}')):
            with self.assertRaises(Unsupported):
                await other.upload("a", BytesIO())
        with patch.object(sayu_compat, "MAX_INPUT_IMAGE_BYTES", 2), self.assertRaises(Unsupported):
            await client.upload("a", BytesIO(b"abc"))
        with patch.dict(sys.modules, aiohttp=None), self.assertRaisesRegex(Unsupported, "aiohttp"):
            await client.upload("a", BytesIO())
        self.configure(custom_url="https://other.invalid/store")
        with self.assertRaises(Unsupported):
            await client.upload("a", BytesIO())
        self.wire.assert_not_called()

    async def test_http_redirect_and_size_are_checked_before_parsing(self):
        client = self.bind("custom")
        for status, payload in ((307, b"[]"), (200, b"x" * (1024 * 1024 + 1))):
            self.respond(payload, status=status)
            with self.assertRaises(Unsupported):
                await client.upload("a", BytesIO())
        self.assertEqual(self.wire.call_count, 2)

    async def test_resolution_checks_every_address_and_the_configured_host(self):
        resolver = transport._resolver(CUSTOM["endpoint"])
        rows = [{"host": "8.8.8.8"}, {"host": "127.0.0.1"}]
        with patch.object(aiohttp.resolver.ThreadedResolver, "resolve", AsyncMock(return_value=rows)) as resolve:
            with self.assertRaises(Unsupported):
                await resolver.resolve("other.invalid", 443)
            resolve.assert_not_awaited()
            with self.assertRaises(Unsupported):
                await resolver.resolve("fixture.invalid", 443)
            rows.pop()
            self.assertEqual(await resolver.resolve("fixture.invalid", 443), rows)

    async def test_delete_requires_success_and_checks_authority_again_after_delay(self):
        client = self.bind("smms")
        with self.assertRaises(Unsupported):
            await client.delete("foreign")
        self.respond(b'{"success":false,"code":"image_repeated","images":"existing","data":{"hash":"same"}}')
        self.assertEqual(await client.upload("a", BytesIO()), "existing")
        with self.assertRaises(Unsupported):
            await client.delete("same")
        self.respond(b'{"success":true,"data":{"hash":"mine","url":"new"}}')
        self.assertEqual(await client.upload("a", BytesIO()), "new")

        async def revoke(delay):
            self.assertEqual(delay, 30)
            self.profile.UPLOAD_GRANTS = []

        with patch.object(asyncio, "sleep", revoke), self.assertRaises(Unsupported):
            await client.delete("mine")
        self.assertEqual(self.wire.call_count, 2)
        self.profile.UPLOAD_GRANTS = [SMMS]
        self.respond(b"{}")
        with patch.object(asyncio, "sleep", AsyncMock()):
            await client.delete("mine")
            with self.assertRaises(Unsupported):
                await client.delete("mine")
        self.assertEqual(self.wire.call_count, 3)
        self.assertEqual(self.wire.call_args.kwargs["url"], SMMS["endpoint"] + "/delete/mine")

    async def test_auto_delete_preflight_and_generation_retirement(self):
        client = self.bind("smms", auto=True)
        with patch.object(self.profile, "UPLOAD_GRANTS", [dict(SMMS, operations=["upload"])]):
            with self.assertRaises(Unsupported):
                await client.upload("a", BytesIO())
        self.wire.assert_not_called()
        self.respond(b'{"success":true,"data":{"hash":"mine","url":"new"}}')
        await client.upload("a", BytesIO())
        await asyncio.sleep(0)
        self.assertEqual(len(self.scope.tasks), 1)
        await self.scope.close()
        self.assertFalse(self.scope.tasks)
        with self.assertRaises(Unsupported):
            await client.delete("mine")
        self.wire.assert_called_once()

    async def test_delayed_deletion_cannot_follow_a_replacement_or_a_new_generation(self):
        client = self.bind("smms")
        self.respond(b'{"success":true,"data":{"hash":"mine","url":"new"}}')
        await client.upload("a", BytesIO())

        async def replace(delay):
            await client.upload("a", BytesIO(b"replacement"))

        async def restart(delay):
            self.install()

        for change in (replace, restart):
            with patch.object(asyncio, "sleep", change), self.assertRaises(Unsupported):
                await client.delete("mine")
        self.assertEqual([call.args[0] for call in self.wire.call_args_list], ["POST", "POST"])

    async def test_s3_sdk_is_lazy_and_never_uses_ambient_credentials(self):
        client = self.bind("s3")
        from gsuid_core.utils.upload.s3 import S3 as Client

        with patch.dict(sys.modules, aioboto3=None):
            for other, key in ((Client("other"), "file"), (client, "../key"), (client, "/key")):
                with self.assertRaises(Unsupported) as error:
                    await other.upload(key, BytesIO())
                self.assertNotIn("aioboto3", str(error.exception))
            with self.assertRaisesRegex(Unsupported, "aioboto3"):
                await client.upload("file", BytesIO())
            with self.assertRaises(Unsupported):
                await client.delete("file")
            unconfigured = self.bind("s3", s3_secret_key="")
            with self.assertRaisesRegex(Unsupported, "explicit credentials"):
                await unconfigured.upload("file", BytesIO())
        self.wire.assert_not_called()
