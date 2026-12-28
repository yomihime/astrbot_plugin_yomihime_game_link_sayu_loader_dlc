"""Source boundaries shared by the host ZIP and the private worker."""

from hashlib import sha256
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from build_local import archive
from sayu_build import bundle, reference


class BundleInputsTest(unittest.TestCase):
    def test_untracked_sources_and_checkout_line_endings_do_not_change_archives(self):
        checkout = Path(self.enterContext(TemporaryDirectory())).resolve()
        host = bundle.source_files("host")
        worker = bundle.worker_sources()
        with bundle.MANIFEST.open("rb") as stream:
            shared = tomllib.load(stream)["shared"]
        for name in shared:
            self.assertEqual(host[bundle.SHARED + name], worker[name])
        for prefix, files in (("", host), ("worker", worker)):
            for name, data in files.items():
                if prefix and name in shared:
                    continue
                path = checkout / prefix / name
                path.parent.mkdir(parents=True, exist_ok=True)
                if name != "logo.png":
                    self.assertNotIn(b"\r\n", data, name)
                    data = data.replace(b"\n", b"\r\n")
                path.write_bytes(data)
        self.assertEqual(host["logo.png"], (ROOT / "logo.png").read_bytes())
        for stray in (
            "packages/sayu_loader/sayu/old.py",
            "packages/sayu_loader/unused.json",
            "worker/obsolete.py",
            "worker/plugin_mys_schema/models/extra.py",
            "worker/plugin_setting_templates/old.py",
        ):
            (checkout / stray).write_bytes(b"untracked")
        self.assertEqual(archive(bundle.source_files("host", checkout)), archive(host))
        self.assertEqual(archive(bundle.worker_sources(checkout)), archive(worker))
        (checkout / "main.py").unlink()
        with self.assertRaises(FileNotFoundError):
            bundle.source_files("host", checkout)
        for name in (
            bundle.MYS_API_PATH,
            "plugin_mys_schema/models/__init__.py",
            next(n for n in worker if n.startswith("plugin_setting_templates/")),
        ):
            path = checkout / "worker" / name
            path.write_bytes(b"# altered\n")
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "pinned"):
                bundle.worker_sources(checkout)
            path.write_bytes(worker[name])

    def test_manifest_rejects_path_escape_and_case_aliases(self):
        checkout = Path(self.enterContext(TemporaryDirectory()))
        (checkout / "test.py").write_text("")
        manifest = checkout / "inputs.toml"
        for member in ("../other.py", "Test.py", "/other.py"):
            manifest.write_text(f'host = ["test.py", "{member}"]\nshared = []\n')
            with (
                self.subTest(member=member),
                patch.object(bundle, "MANIFEST", manifest),
                self.assertRaisesRegex(ValueError, "invalid or duplicate"),
            ):
                bundle.source_files("host", checkout)

    def test_pin_checks_raw_native_bytes_and_does_not_retry_a_local_mismatch(self):
        checkout = Path(self.enterContext(TemporaryDirectory()))
        raw = b"data\r\n"
        digest = sha256(raw).hexdigest()
        source = checkout / "source.py"
        read = reference.verified_source
        with patch.object(
            reference, "urlopen", side_effect=AssertionError("unexpected download")
        ):
            with self.assertRaises(FileNotFoundError):
                read(checkout, source.name, digest)
            source.write_bytes(raw)
            self.assertEqual(read(checkout, source.name, digest, limit=len(raw)), raw)
            source.write_bytes(raw + b"tail")
            with self.assertRaisesRegex(ValueError, "oversized"):
                read(checkout, source.name, digest, limit=len(raw))
            source.write_bytes(b"data\n")
            with self.assertRaisesRegex(ValueError, "checksum"):
                read(checkout, source.name, digest)

    def test_contract_entry_points_can_relaunch_in_isolated_mode(self):
        other = self.enterContext(TemporaryDirectory())
        for name in (
            "ai/ai_command_contract.py",
            "integration/check_local.py",
            "inventory/contract_inventory.py",
        ):
            with self.subTest(name=name):
                result = subprocess.run(
                    [sys.executable, "-IB", ROOT / "tests/contracts" / name, "--help"],
                    cwd=other,
                    capture_output=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(b"--help", result.stdout)
