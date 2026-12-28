"""Compare framework and plugin catalog lifecycles without booting either server."""

import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "worker"))
sys.path.insert(0, str(ROOT / "scripts"))
from sayu_build.reference import COMMIT, REFERENCE  # noqa: E402
from sayu_build import locale as locale_assets  # noqa: E402
from sayu_build.locale import I18N_DIGEST, MEMBER, verified_locales  # noqa: E402
from plugin_i18n import Catalog, install_i18n  # noqa: E402


def exercise(api, work, config):
    def create(file, content):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")

    plugin = work / "example"
    locale = plugin / "locales"
    create(
        locale / "en.json",
        {
            "lang.name": "conflict",
            "x.title": "{who}",
            "📦 example": "record",
            "log.core.sample": "event",
            "nonstr": 3,
        },
    )
    create(locale / "zh-cn" / "a.json", {"x.title": "first"})
    create(locale / "zh-cn" / "b.json", {"x.title": "问候 {who}", "only.zh": "中文"})
    create(locale / "custom-lang" / "x.json", {"lang.name": "Custom"})
    other = work / "other"
    create(other / "locales" / "en.json", {"x.title": "collision", "other": "second"})
    result = []
    result.append(
        (api.available_language_codes(), api.lang_display_name("ja"), api.get_lang())
    )
    result.append(api.discover_and_register_plugin_locales(plugin))
    result.append(api.discover_and_register_plugin_locales(other))
    result.append(
        (
            api.supported_langs(),
            api.t("x.title", who="A"),
        )
    )
    config["LANGUAGE"] = "en"
    result.append(
        (
            api.t("x.title", lang="invalid", who="B"),
            api.t("only.zh"),
            api.t("example"),
            api.t("📦 example"),
            api.t("log.core.sample"),
        )
    )
    try:
        api.t("x.title", unexpected="x")
    except KeyError as exc:
        result.append(("KeyError", exc.args))
    create(locale / "en.json", {"x.new": "replacement", "lang.name": "override"})
    result.append(
        api.register_plugin_locales(
            "example", locale, reload=True, override_framework=True
        )
    )
    result.append((api.lang_display_name("en"), api.t("x.new")))
    api.unregister_plugin_locales("example")
    result.append((api.t("x.new"), api.t("lang.name"), api.t("other")))
    api.load_catalogs()
    config["LANGUAGE"] = "invalid"
    result.append(
        (api.lang_display_name("en"), api.get_lang(), api.t("other", lang="en"))
    )
    return result


class LocaleTest(unittest.TestCase):
    def test_offline_worker_does_not_fetch_missing_catalogs(self):
        with patch.object(locale_assets, "_fetch", side_effect=AssertionError):
            with self.assertRaises(FileNotFoundError):
                verified_locales(None, offline=True)

    def test_public_log_emoji_changes_stay_in_one_installation(self):
        framework = {"emoji": {"help": "📘", "misc": "ℹ️"}}
        first, second = ModuleType("first"), ModuleType("second")
        with patch("plugin_i18n._framework", return_value=framework):
            install_i18n(first)
            first.LOG_MODULE_EMOJI["help"] = "📦"
            install_i18n(second)
            self.assertEqual(first.emoji_for_log_key("log.help.title"), "📦")
            self.assertEqual(second.emoji_for_log_key("log.help.title"), "📘")
            self.assertEqual(second.emoji_for_log_key("log.unknown.title"), "ℹ️")
            self.assertEqual(framework["emoji"]["help"], "📘")

    def test_lifecycle_without_framework_checkout(self):
        framework = {
            "catalogs": {"en": {"shared": "base"}, "zh-cn": {}},
            "emoji": {"misc": "!"},
            "leading": r"^📦\s*",
        }
        with tempfile.TemporaryDirectory() as tmp:
            plugin = Path(tmp) / "Game"
            locales = plugin / "locales"
            locales.mkdir(parents=True)
            (locales / "en.json").write_text('{"shared":"override","new":"user {who}"}')
            api = Catalog(tmp, data=framework, read_language=lambda: "en")
            self.assertEqual(api.discover_and_register_plugin_locales(plugin), 1)
            self.assertEqual(api.plugin_locale_key_count("Game"), 1)
            self.assertEqual(api.t("shared"), "base")
            self.assertEqual(api.t("new", who="A"), "user A")
            api.unregister_plugin_locales("Game")
            self.assertEqual(api.t("new"), "new")
            self.assertEqual(api.t("log.unknown.message"), "! log.unknown.message")
            with self.assertRaises(ValueError):
                api.register_plugin_locales("outside", Path(tmp).parent)

    @unittest.skipUnless(
        (REFERENCE / "gsuid_core/i18n.py").is_file(),
        "needs pinned native comparison source",
    )
    def test_native_comparison(self):
        self.assertTrue(locale_assets.BASE.endswith(f"/{COMMIT}/"))
        self.assertEqual(locale_assets.REFERENCE, REFERENCE)
        path = REFERENCE / "gsuid_core/i18n.py"
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), I18N_DIGEST)
        spec = importlib.util.spec_from_file_location("_native_i18n_contract", path)
        native = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(native)
        assets = json.loads(verified_locales()[MEMBER])
        self.assertEqual(assets["catalogs"], native._catalogs)
        with tempfile.TemporaryDirectory() as tmp:
            config = {"LANGUAGE": "zh-cn"}
            core = ModuleType("gsuid_core.config")
            core.core_config = SimpleNamespace(get_config=config.get)
            with patch.dict(sys.modules, {"gsuid_core.config": core}):
                expected = exercise(native, Path(tmp) / "native", config)
            config["LANGUAGE"] = "zh-cn"
            api = Catalog(tmp, assets, lambda: config["LANGUAGE"])
            for value in (None, "", "🔔 key", "🔔 📦 key"):
                self.assertEqual(api.strip_leading_emoji(value), native.strip_leading_emoji(value))
            actual = exercise(api, Path(tmp) / "port", config)
            self.assertEqual(actual, expected)
