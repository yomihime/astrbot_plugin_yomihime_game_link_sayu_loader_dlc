"""Plugin API identity and lifetime at the worker's assembly boundary."""

import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat as host  # noqa: E402
from port_errors import Unsupported  # noqa: E402


class WorkerApiTests(IsolatedAsyncioTestCase):
    async def test_utility_service_survives_failed_registration_but_not_reinstall(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            host.install("Clock", "", root / "clock", runtime_mode="package")
            from gsuid_core import bot, data_store, segment, sv

            resource = data_store.get_res_path
            saved = resource(["Clock", "records"]) / "last.txt"
            saved.write_text("12:00")
            self.assertEqual(resource(saved), saved)

            self.assertIs(bot.Bot, host.Bot)
            self.assertIs(segment.MessageSegment, host.MessageSegment)
            self.assertIs(sv.SV, host.SV)
            self.assertIs(sv.Plugins, host.Plugins)
            service = sv.SV("time")

            @service.on_fullmatch("now", prefix=False)
            async def report(bot, event):
                await bot.send(segment.MessageSegment.text("12:00"))

            routes = host._routes
            with self.assertRaises(RuntimeError), host.registration_scope():

                @service.on_fullmatch("now", prefix=False)
                async def other(bot, event):
                    await bot.send("unexpected")

                raise RuntimeError("plugin import failed")

            identity = dict(actor_id="reader", conversation_kind="direct")
            self.assertEqual(
                await host.dispatch("now", **identity), [{"text": "12:00"}]
            )
            self.assertEqual(len(routes), 1)
            host.install("Notes", "", root / "notes", runtime_mode="package")
            with self.assertRaises(Unsupported):
                resource("old-task")
            self.assertFalse((root / "notes/resources/old-task").exists())
            self.assertEqual(saved.read_text(), "12:00")
            self.assertIsNot(host._routes, routes)
            self.assertEqual(host.registered_triggers(), [])
            self.assertIn("time", sv.SL.lst)
            with self.assertRaises(Unsupported):
                service.on_fullmatch("later")(report)
            with self.assertRaises(host.NoMatch):
                await host.dispatch("now", **identity)

    def test_restricted_utility_without_game_manifest_has_no_remote_images(self):
        profile = SimpleNamespace(
            OFFLINE=True, RUNTIME_MODE="package", PUBLIC_RESOURCES_ONLY=True
        )
        with (
            TemporaryDirectory() as folder,
            patch.dict(
                sys.modules,
                {"game_profile": profile, "gsuid_core.utils._mihoyo_compat": None},
            ),
            patch.object(host, "PublishedImages", wraps=host.PublishedImages) as images,
        ):
            host.install("Notes", "", folder)
            self.assertEqual(host.active_account_routes(), [])
            self.assertEqual(images.call_args.kwargs["verified_urls"], ())
