"""Pinned offline assets and their plugin-facing lifetime."""

import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "worker"))
sys.path.insert(0, str(ROOT / "scripts"))
from sayu_build import plugin_local as local_assets
from plugin_address_defaults import AddressDefaults
from port_errors import Unsupported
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
        with TemporaryDirectory() as tmp:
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
        with TemporaryDirectory() as tmp:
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


class LocalInterfaces(unittest.TestCase):
    def test_read_only_address_defaults_expire_with_profile(self):
        generation = SimpleNamespace(retired=False)
        with patch.dict(sys.modules, {"gsuid_core.app_life": generation}):
            defaults = AddressDefaults(("192.0.2.1", "::1"))
            defaults.get_config("TRUSTED_IPS").clear()
            self.assertEqual(defaults.get_config("TRUSTED_IPS"), ["192.0.2.1", "::1"])
            with self.assertRaises(Unsupported):
                defaults.get_config("WS_TOKEN")
            generation.retired = True
            with self.assertRaises(Unsupported):
                defaults.get_config("TRUSTED_IPS")

    def test_only_declared_literal_is_extracted(self):
        source = b'CORE_CONFIG: dict = {"other": fail(), "TRUSTED_IPS": ["192.0.2.20"]}'
        for value in (b'["192.0.2.20"]', b'["x", 1]', b'"bad"', b"fail()"):
            data = source.replace(b'["192.0.2.20"]', value)
            with self.subTest(value=value), patch.object(local_assets, "verified_source", return_value=data):
                if data == source:
                    self.assertEqual(local_assets._address_defaults(None), ("192.0.2.20",))
                else:
                    with self.assertRaises(ValueError):
                        local_assets._address_defaults(None)

    def test_ambr_requires_both_digest_and_exact_literal_tables(self):
        valid = b"GROW_CURVE_LIST = []\nWEAPON_GROW_CURVE = {}\nPROP_MAP = {}\n"
        folder = Path(self.enterContext(TemporaryDirectory()))
        source = folder / local_assets.AMBR
        source.parent.mkdir(parents=True)
        source.write_bytes(valid)
        with self.assertRaisesRegex(ValueError, "checksum"):
            local_assets._ambr(folder)
        with patch.object(local_assets, "AMBR_SHA256", hashlib.sha256(valid).hexdigest()):
            self.assertEqual(local_assets._ambr(folder), local_assets.NOTICE + valid)
        for data in (
            valid + b"other = 1\n",
            valid + b"fail()\n",
            valid.replace(b"[]", b"{}"),
            valid.replace(b"PROP_MAP = {}", b""),
            valid.replace(b"[]", b"fail()"),
        ):
            source.write_bytes(data)
            with (
                self.subTest(source=data),
                patch.object(local_assets, "AMBR_SHA256", hashlib.sha256(data).hexdigest()),
                self.assertRaises(ValueError),
            ):
                local_assets._ambr(folder)
