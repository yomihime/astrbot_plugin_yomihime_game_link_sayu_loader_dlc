"""A failed preparation must not publish a new interpreter."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
from sayu_build import environments
from sayu_build.plugin_profiles import local_binding, prepare_plugin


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


class PrivatePreparationTest(unittest.TestCase):
    def test_stale_pointers_need_preparation_and_unsafe_names_are_rejected(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pointer = root / "environment.json"
        lock = b"fixture==1\n"
        for data in (b"{", b"\xff", b"null", b"[]", b"{}", b'{"environment":"env-old"}'):
            pointer.write_bytes(data)
            with self.subTest(data=data), self.assertRaisesRegex(RuntimeError, "prepare.py"):
                environments.selected(root, lock)
            self.assertEqual(pointer.read_bytes(), data)
        for name in ("../env-test", "env-old/other", "env-old\\other"):
            pointer.write_text(json.dumps({"environment": name}))
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "environment name"):
                environments.selected(root, lock)

    def test_all_private_workers_pin_the_shared_html_parser(self):
        profiles = SCRIPTS.parent / "profiles"
        for game in json.loads((profiles / "lock.json").read_bytes()):
            pins = dict(
                line.split("==", 1)
                for line in (profiles / f"{game}-requirements.txt").read_text("utf8").splitlines()
                if line and not line.startswith("#")
            )
            with self.subTest(game=game):
                self.assertTrue({"beautifulsoup4", "lxml", "soupsieve"} <= pins.keys())

    def test_reused_environment_checks_installed_distribution(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = root / "env-fixture"
            environments.venv.EnvBuilder(with_pip=False).create(env)
            exe = environments.python_path(env)
            purelib = subprocess.check_output(
                [
                    str(exe),
                    "-IB",
                    "-c",
                    "import sysconfig;print(sysconfig.get_path('purelib'))",
                ],
                text=True,
            ).strip()
            metadata = Path(purelib) / "fixture-1.dist-info" / "METADATA"
            metadata.parent.mkdir()
            metadata.write_text("Name: fixture\nVersion: 1\n", encoding="ascii")
            lock = b"fixture==1\n"
            (env / "requirements.txt").write_bytes(lock)
            (root / "environment.json").write_text(
                json.dumps(
                    {
                        "environment": env.name,
                        "requirements": hashlib.sha256(lock).hexdigest(),
                    }
                ),
                encoding="ascii",
            )
            self.assertEqual(environments.selected(root, lock)[0], exe)
            # A damaged immutable binding must never select the newer live pointer.
            for record in (None, {}, {"environment": "env-missing"}):
                with self.subTest(record=record), self.assertRaisesRegex(RuntimeError, "prepare.py"):
                    environments.selected(root, lock, record=record)
            metadata.write_text("Name: fixture\nVersion: 2\n", encoding="ascii")
            with self.assertRaises(subprocess.CalledProcessError):
                environments.selected(root, lock)

    def test_unhealthy_install_keeps_previous_selection(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pointer = root / "environment.json"
            previous = {
                "environment": "env-previous",
                "requirements": "old",
                "base": [],
            }
            pointer.write_text(json.dumps(previous), encoding="utf-8")
            old = root / previous["environment"]
            old.mkdir()
            lock = root / "lock.txt"
            lock.write_text("example==1\n", encoding="utf-8")
            error = subprocess.CalledProcessError(1, ["pip", "check"])
            with (
                patch.object(environments.venv, "EnvBuilder"),
                patch.object(
                    environments.subprocess, "run", side_effect=[None, error]
                ) as run,
                self.assertRaises(subprocess.CalledProcessError),
            ):
                environments.prepare_environment(root, lock)
            self.assertIn("--no-deps", run.call_args_list[0].args[0])
            self.assertIn("https://pypi.org/simple", run.call_args_list[0].args[0])
            self.assertEqual(run.call_args_list[1].args[0][-1], "check")
            self.assertEqual(json.loads(pointer.read_bytes()), previous)
            self.assertEqual(list(root.glob("env-*")), [old])

    def test_audit_records_readonly_attempts_and_allows_memory_sqlite(self):
        program = """
import os, sqlite3, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from contracts.inventory.audit_package_init import guard_files
source = Path.cwd() / "source"
data = Path.cwd() / "data"
source.mkdir()
data.mkdir()
outside_fd = os.open(Path.cwd() / "outside", os.O_CREAT | os.O_RDWR)
attempts = guard_files(source, (data,))
source.mkdir(exist_ok=True)
assert not attempts
sqlite3.connect(":memory:").close()
try:
    (source / "asset").write_bytes(b"unexpected")
except PermissionError:
    assert attempts == {("open", "asset"): 1}
else:
    raise AssertionError("source write allowed")
(data / "asset").write_bytes(b"private")
with os.fdopen(os.open(data / "asset", os.O_RDWR), "wb") as allowed:
    allowed.write(b"owned")
try:
    os.fdopen(outside_fd, "wb", closefd=False)
except PermissionError:
    pass
else:
    raise AssertionError("outside descriptor allowed")
os.close(outside_fd)
"""
        with tempfile.TemporaryDirectory() as temp:
            subprocess.run(
                [sys.executable, "-IB", "-c", program, str(SCRIPTS.parent / "tests")],
                cwd=temp,
                check=True,
            )
