"""Local plugin preparation must not publish an unusable worker interpreter."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from sayu_build import environments  # noqa: E402
from sayu_build.plugin_profiles import local_binding, prepare_plugin  # noqa: E402


class PluginEnvironmentTests(unittest.TestCase):
    def test_bundled_environments_include_app_life_dependencies(self):
        profiles = ROOT / "profiles"
        for name in ("worker", *json.loads((profiles / "lock.json").read_bytes())):
            with self.subTest(profile=name):
                lines = (profiles / f"{name}-requirements.txt").read_text().splitlines()
                pins = {row.partition("==")[0] for row in lines}
                self.assertLessEqual({"fastapi", "starlette"}, pins)
                environments.require_plugin_sdk((profiles / f"{name}-requirements.txt").read_bytes())

    def test_stale_or_conflicting_sdk_is_rejected_before_environment_selection(self):
        sdk_pin = f"gscore-sdk=={environments.SDK_VERSION}"
        pin = f"{sdk_pin}\nstructlog=={environments.STRUCTLOG_VERSION}"
        environments.require_plugin_sdk(pin.replace("-", "_").encode())
        for lock in (
            "", sdk_pin, "gscore-sdk==0.0.1", pin + "\ngscore_sdk==0.1",
            pin + "\ngsuid-core==0.13.0", pin + "\nstructlog==0",
        ):
            with self.subTest(lock=lock), self.assertRaisesRegex(ValueError, "gscore-sdk|gsuid_core|structlog"):
                local_binding(Path.cwd(), dict(module_id="notes", requirements=lock))

    def test_missing_worker_import_preserves_both_selections(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            directory = root / "plugins" / "notes"
            old = directory / "env-old"
            old.mkdir(parents=True)
            environment = directory / "environment.json"
            environment.write_text(
                json.dumps({"environment": old.name, "requirements": "old"})
            )
            binding = directory / "plugin.json"
            binding.write_bytes(b'{"snapshot_sha256": "previous"}')
            previous = environment.read_bytes(), binding.read_bytes()
            source = root / "notes.py"
            source.write_text("raise AssertionError('must not execute plugin code')")
            lock = root / "requirements.txt"
            lock.write_text(
                f"idna==3.20\ngscore-sdk=={environments.SDK_VERSION}\n"
                f"structlog=={environments.STRUCTLOG_VERSION}\n"
            )

            # Simulate a successful install and pip check. Run the actual import
            # probe with site packages disabled to model missing dependencies.
            run = subprocess.run

            def candidate(command, **kwargs):
                if "-m" in command and "pip" in command:
                    return
                self.assertIn("-c", command)
                return run(
                    [sys.executable, "-ISB", *command[2:]],
                    capture_output=True,
                    **kwargs,
                )

            with (
                patch.object(environments.venv, "EnvBuilder"),
                patch.object(environments.subprocess, "run", side_effect=candidate),
                self.assertRaises(subprocess.CalledProcessError) as error,
            ):
                prepare_plugin(root, source, "notes", requirements=lock)
            self.assertIn(b"ModuleNotFoundError", error.exception.stderr)
            self.assertEqual((environment.read_bytes(), binding.read_bytes()), previous)
            self.assertEqual(list(directory.glob("env-*")), [old])

    def test_reused_environment_checks_imports_without_default_version_pins(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            lock = root / "requirements.txt"
            lock.write_bytes(b"msgspec==0.19.0\n")
            exe = environments.python_path(root / "env-existing")
            record = {"base": [str(Path(sys._base_executable).resolve()), sys.version]}
            with (
                patch.object(environments, "selected", return_value=(exe, record)),
                patch.object(environments.subprocess, "run") as run,
            ):
                self.assertEqual(
                    environments.prepare_environment(root, lock, worker=True), exe
                )
            command = run.call_args.args[0]
            self.assertEqual(command[:3], [str(exe), "-IB", "-c"])
            self.assertIn("plugin_runtime", command[3])
            self.assertNotIn("pydantic_ai", command[3])
            self.assertEqual(Path(command[4]), ROOT / "worker")
