"""Local renderer file boundaries, initialization and retirement."""

import asyncio
import sys
import tempfile
from importlib import import_module
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import Mock, patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "worker"), str(ROOT / "scripts")]
from plugin_downloads import Downloads
from plugin_render import install_render
from port_errors import Unsupported
from sayu_build.html import verified_html
from sayu_build.reference import REFERENCE


def package(name):
    module = sys.modules[name] = ModuleType(name)
    module.__path__ = []
    parent, _, child = name.rpartition(".")
    if parent:
        setattr(sys.modules[parent], child, module)
    return module


class RenderContractTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.source = self.root / "plugin"
        self.source.mkdir()
        self.enterContext(patch.dict(sys.modules))
        package("gsuid_core")
        package("gsuid_core.utils")
        self.life = SimpleNamespace(retired=False)
        install_render(package, self.source, self.root, self.life)
        self.scope = sys.modules["gsuid_core._render_scope"]

    def test_inputs_are_relative_to_plugin(self):
        self.assertEqual(self.scope.file("card.css"), self.source / "card.css")
        for path in (self.root / "card.css", "../card.css"):
            with self.assertRaises(Unsupported):
                self.scope.file(path)

    def test_hardlinks_are_rejected(self):
        outside = self.root / "card.css"
        outside.write_bytes(b"private")
        link = self.source / "card.css"
        try:
            link.hardlink_to(outside)
        except PermissionError:
            self.skipTest("filesystem denied creation of the fixture hard link")
        with self.assertRaises(Unsupported):
            self.scope.file(link)

    @skipUnless(REFERENCE.is_dir(), "requires local pinned renderer and fonts")
    async def test_zip_layout_shared_owners_and_real_render(self):
        files = verified_html()
        worker = self.root / "worker.pyz"
        fonts = BytesIO()
        with ZipFile(fonts, "w") as archive:
            for name in ("MiSansVF.ttf", "TwemojiMozilla-colr.woff2"):
                archive.write(REFERENCE / "gsuid_core/utils/fonts" / name, "fonts/" + name)
        with ZipFile(worker, "w") as archive:
            for name, data in files.items():
                archive.writestr(name, data)
            archive.writestr("plugin_help_assets.zip", fonts.getvalue())
            archive.write(ROOT / "worker/plugin_help.py", "plugin_help.py")
        sys.modules["gsuid_core.utils"].__path__ = [str(worker / "plugin_utils")]
        sys.modules.pop("plugin_help", None)
        with patch.object(sys, "path", [str(worker), *sys.path]):
            plugin_help = import_module("plugin_help")
        assets = plugin_help._Assets(self.root, self.source)
        plugin_help._assets = assets
        root = assets.root()
        self.addCleanup(assets.directory.cleanup)
        package("gsuid_core.logger").logger = Mock()
        package("gsuid_core.i18n").t = lambda key, **kw: key
        package("gsuid_core.utils.fonts")
        primary = root / "fonts/MiSansVF.ttf"
        package("gsuid_core.utils.fonts.fonts").FONT_ORIGIN_PATH = primary
        html = import_module("gsuid_core.utils.html_render")
        module = Path(html.__file__)
        self.assertEqual(module.read_bytes(), files["plugin_utils/html_render/__init__.py"])
        emoji = module.parent.parent / "fonts/TwemojiMozilla-colr.woff2"
        self.assertTrue(emoji.is_file())
        with self.assertRaises(FileNotFoundError):
            html.register_html_font("missing.ttf", name="Shared")
        with self.assertRaises(Unsupported):
            html.register_html_font(worker, name="Shared")
        self.assertFalse(html.register_html_font(b"invalid", name="Shared"))
        for weight in (400, 700):
            self.assertTrue(html.register_html_font(primary, name="Shared", weight=weight, plugin="a"))
        self.assertTrue(html.register_html_font(primary, name="shared", weight=400, plugin="b"))
        self.assertFalse(html.register_html_font(emoji, name="Shared", weight=700, plugin="b"))
        self.assertEqual(html.get_registered_html_fonts()[0].plugins, ("a", "b"))
        self.assertEqual(html.unregister_html_fonts("a"), 2)
        remaining, = html.get_registered_html_fonts()
        self.assertEqual((remaining.name, remaining.weight, remaining.plugins), ("Shared", 400, ("b",)))
        with patch.object(Path, "home", side_effect=AssertionError("user font probe")):
            mono = html._find_mono_font()
            first = Path(r"C:\Windows\Fonts\consola.ttf")
            if first.is_absolute() and first.is_file() and first.resolve() == first:
                self.assertEqual(mono, first.read_bytes())
                with self.assertRaises(Unsupported):
                    html.register_html_font(first, name="Arbitrary")
            png = await html.render_html_to_bytes("<div>测试 123</div>", max_width=240, font_families=["Shared"])
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) > 100)
        self.assertEqual(html.unregister_html_fonts("b"), 1)
        self.assertEqual(html.get_registered_html_fonts(), ())
        emoji.write_bytes(b"changed")
        with self.assertRaises(Unsupported):
            html.register_html_font(emoji, name="Changed")
        self.life.retired = True
        with self.assertRaises(Unsupported):
            html.get_registered_html_fonts()
        with self.assertRaises(Unsupported):
            html._find_mono_font()


class RenderLifecycleTest(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.life = SimpleNamespace(retired=False)
        self.enterContext(patch.dict(sys.modules, {"gsuid_core.app_life": self.life}))

    async def test_private_cache_checks_the_generation_before_replace(self):
        port = Downloads(self.root)
        target = self.root / "card.png"
        target.write_bytes(b"previous")

        def start_writing(**kwargs):
            stream = tempfile.NamedTemporaryFile(**kwargs)
            self.life.retired = True
            return stream

        with patch("plugin_downloads.NamedTemporaryFile", side_effect=start_writing):
            with self.assertRaises(Unsupported):
                await port._publish(target, b"replacement")
        self.assertEqual(target.read_bytes(), b"previous")
        self.assertEqual(list(self.root.iterdir()), [target])

    async def test_queued_render_and_finished_result_check_the_generation(self):
        def package(name):
            sys.modules[name] = ModuleType(name)
            return sys.modules[name]

        package("gsuid_core.utils")
        install_render(package, self.root, self.root, self.life)
        scope = sys.modules["gsuid_core._render_scope"]
        calls = []

        async def retire_queued(invoke):
            self.life.retired = True
            return invoke()

        with patch.object(asyncio, "to_thread", retire_queued):
            with self.assertRaises(Unsupported):
                await scope.run(calls.append, "stale")
        self.assertEqual(calls, [])
        self.life.retired = False
        with self.assertRaises(Unsupported):
            await scope.run(setattr, self.life, "retired", True)
