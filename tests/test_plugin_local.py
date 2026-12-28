"""The packaged address rules never need a host connection or a host config."""

from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(
    sys, "path", [str(ROOT / "scripts"), str(ROOT / "worker"), *sys.path]
):
    from sayu_build import plugin_local as assets
    from plugin_address_defaults import AddressDefaults
    from port_errors import Unsupported


class LocalInterfaces(TestCase):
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
        with patch.object(assets, "verified_source", return_value=source):
            self.assertEqual(assets._address_defaults(None), ("192.0.2.20",))
        for invalid in (b'["x", 1]', b'"bad"', b"fail()"):
            bad = source.replace(b'["192.0.2.20"]', invalid)
            with patch.object(assets, "verified_source", return_value=bad):
                with self.assertRaises(ValueError):
                    assets._address_defaults(None)

    def test_ambr_requires_both_digest_and_exact_literal_tables(self):
        valid = b"GROW_CURVE_LIST = []\nWEAPON_GROW_CURVE = {}\nPROP_MAP = {}\n"
        folder = Path(self.enterContext(TemporaryDirectory()))
        source = folder / assets.AMBR
        source.parent.mkdir(parents=True)
        source.write_bytes(valid)
        with self.assertRaisesRegex(ValueError, "checksum"):
            assets._ambr(folder)
        with patch.object(assets, "AMBR_SHA256", sha256(valid).hexdigest()):
            self.assertEqual(assets._ambr(folder), assets.NOTICE + valid)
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
                patch.object(assets, "AMBR_SHA256", sha256(data).hexdigest()),
                self.assertRaises(ValueError),
            ):
                assets._ambr(folder)
