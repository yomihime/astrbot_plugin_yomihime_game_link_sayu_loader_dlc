"""Private worker interpreter selection, dependencies and architecture."""

import asyncio
import ctypes
import hashlib
import json
import subprocess
import sys
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path[:0] = [str(SCRIPTS), str(ROOT / "worker"), str(ROOT / "tests")]
import worker_architecture as architecture
from contracts.support.runtime_fixture import adapter
from sayu_build import environments
from sayu_build.plugin_profiles import local_binding, prepare_plugin


class PluginEnvironmentTests(unittest.TestCase):
    def test_profile_dependency_pins(self):
        profiles = ROOT / "profiles"
        for name in ("worker", *json.loads((profiles / "lock.json").read_bytes())):
            with self.subTest(profile=name):
                lock = (profiles / f"{name}-requirements.txt").read_bytes()
                pins = {line.split("==", 1)[0] for line in lock.decode().splitlines()}
                self.assertLessEqual({"fastapi", "starlette"}, pins)
                if name != "worker":
                    self.assertLessEqual({"beautifulsoup4", "lxml", "soupsieve"}, pins)
                environments.require_plugin_sdk(lock)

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
            exe.parent.mkdir(parents=True)
            exe.touch()
            record = {"base": [str(Path(sys._base_executable).resolve()), sys.version]}
            with (
                patch.object(environments, "selected", return_value=(exe, record)),
                patch.object(environments.subprocess, "run") as run,
            ):
                self.assertEqual(
                    environments.prepare_environment(root, lock, worker=True), exe
                )
            command = run.call_args.args[0]
            self.assertEqual(command[1:3], ["-IB", "-c"])
            self.assertTrue(exe.samefile(command[0]))
            if os.name == "nt":
                self.assertTrue(command[0].startswith("\\\\?\\"))
            else:
                self.assertEqual(command[0], str(exe))
            self.assertIn("plugin_runtime", command[3])
            self.assertNotIn("pydantic_ai", command[3])
            self.assertEqual(Path(command[4]), ROOT / "worker")

    def test_stale_pointers_need_preparation_and_unsafe_names_are_rejected(self):
        root = Path(self.enterContext(TemporaryDirectory()))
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

    def test_reused_environment_checks_installed_distribution(self):
        with TemporaryDirectory() as temp:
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

    def test_windows_upgrade_keeps_legacy_environment_and_rebuilds_only_when_needed(self):
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        profile, depot = home / "profiles/Notes", home / "cache/key"
        depot.parent.mkdir()
        old = profile / "env-previous"
        exe = environments.python_path(old)
        exe.parent.mkdir(parents=True)
        exe.touch()
        old_lock, new_lock = b"pkg==1", b"pkg==2"
        (old / "requirements.txt").write_bytes(old_lock)
        previous = json.dumps({
            "environment": old.name,
            "requirements": hashlib.sha256(old_lock).hexdigest(),
            "base": [str(Path(sys._base_executable).resolve()), sys.version],
        }).encode()
        pointer = profile / "environment.json"
        pointer.write_bytes(previous)

        def prepare(lock):
            return environments.prepare_binding(profile, lock, worker=True, stage=home, depot=depot)

        def create(path):
            candidate = environments.python_path(path)
            candidate.parent.mkdir()
            candidate.touch()
            self.assertEqual(
                json.loads((home / "creating.json").read_bytes()), ["Notes", path.name, "local"]
            )

        with (
            patch.object(environments, "verify_versions") as versions,
            patch.object(environments, "verify_environment") as validate,
            patch.object(environments.venv, "EnvBuilder") as builder,
            patch.object(environments.subprocess, "run") as install,
        ):
            builder.return_value.create.side_effect = create
            self.assertEqual(prepare(old_lock)[0], exe)
            versions.assert_called_once_with(exe, old_lock)
            validate.assert_called_once_with(exe, old_lock, worker=True)
            self.assertFalse(depot.exists())
            install.side_effect = subprocess.CalledProcessError(1, "pip")
            with self.assertRaises(subprocess.CalledProcessError):
                prepare(new_lock)
            self.assertEqual(list(depot.iterdir()), [])
            self.assertFalse((home / "creating.json").exists())
            install.side_effect = None
            candidate, record = prepare(new_lock)
            self.assertTrue(candidate.is_relative_to(depot))
            self.assertEqual(prepare(new_lock), (candidate, record))
            self.assertEqual(install.call_count, 2)
            self.assertEqual(pointer.read_bytes(), previous)
            self.assertEqual((old / "requirements.txt").read_bytes(), old_lock)
            self.assertEqual(json.loads((depot / "environment.json").read_bytes()), record)

    def test_unhealthy_install_keeps_previous_selection(self):
        with TemporaryDirectory() as temp:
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
        with TemporaryDirectory() as temp:
            subprocess.run(
                [sys.executable, "-IB", "-c", program, str(SCRIPTS.parent / "tests")],
                cwd=temp,
                check=True,
            )


class WindowsArchitectureTests(unittest.TestCase):
    def test_native_and_emulated_environments(self):
        cases = [
            (0, 0x014C, "x86", None),
            (0, 0x8664, "AMD64", None),
            (0, 0xAA64, "ARM64", None),
            (0x014C, 0x8664, "x86", "AMD64"),
            (0x014C, 0xAA64, "x86", "ARM64"),
            (0x8664, 0xAA64, "AMD64", "ARM64"),
            (0x01C4, 0xAA64, "ARM", "ARM64"),
        ]
        cases.extend((process, native, None, None) for process, native in (
            (0, 0), (0xFFFF, 0x8664), (0x014C, 0xFFFF),
        ))
        for process, native, expected_process, expected_native in cases:
            env = {"PROCESSOR_ARCHITEW6432": "stale"} if expected_process else {}
            with (
                self.subTest(process=process, native=native),
                patch.object(architecture, "os", SimpleNamespace(name="nt", environ=env)),
                patch.object(architecture, "_windows_machines", return_value=(process, native)),
            ):
                if expected_process is None:
                    with self.assertRaises(architecture.UnsupportedWindowsArchitecture):
                        architecture.configure_worker_architecture()
                    self.assertEqual(env, {})
                else:
                    architecture.configure_worker_architecture()
                    self.assertEqual(env["PROCESSOR_ARCHITECTURE"], expected_process)
                    self.assertEqual(env.get("PROCESSOR_ARCHITEW6432"), expected_native)

    def test_nonwindows_never_queries_windows(self):
        query = Mock(side_effect=AssertionError("unexpected Windows query"))
        with (
            patch.object(architecture, "os", SimpleNamespace(name="posix", environ={})),
            patch.object(architecture, "_windows_machines", query),
        ):
            architecture.configure_worker_architecture()

    @unittest.skipUnless(os.name == "nt", "Windows system information ABI")
    def test_legacy_api_and_failed_modern_query(self):
        legacy = SimpleNamespace(
            GetSystemInfo=lambda ptr: setattr(ptr._obj, "architecture", 0),
            GetNativeSystemInfo=lambda ptr: setattr(ptr._obj, "architecture", 9),
        )
        with patch.object(ctypes, "WinDLL", return_value=legacy):
            self.assertEqual(architecture._windows_machines(), (0x014C, 0x8664))
        modern = SimpleNamespace(IsWow64Process2=Mock(return_value=0))
        with (
            patch.object(ctypes, "WinDLL", return_value=modern),
            patch.object(ctypes, "get_last_error", return_value=5),
            self.assertRaises(OSError) as failed,
        ):
            architecture._windows_machines()
        self.assertEqual(failed.exception.winerror, 5)


@unittest.skipUnless(os.name == "nt", "Windows worker subprocess")
class WorkerSpawnArchitectureTests(unittest.IsolatedAsyncioTestCase):
    async def test_scrubbed_subprocess_reports_its_own_architecture(self):
        probe = """import json, os, platform
from worker_architecture import configure_worker_architecture
platform.machine()  # Exercise a cache primed before worker startup.
configure_worker_architecture()
print(json.dumps([platform.machine(), os.environ["PROCESSOR_ARCHITECTURE"],
                  os.environ.get("PROCESSOR_ARCHITEW6432"),
                  "SAYU_TEST_PRIVATE" in os.environ, "HTTPS_PROXY" in os.environ]))
"""
        process, native = architecture._machine_names(*architecture._windows_machines())
        with TemporaryDirectory() as folder:
            root = Path(folder)
            with ZipFile(root / "worker.pyz", "w") as archive:
                archive.write(
                    ROOT / "worker/worker_architecture.py", "worker_architecture.py"
                )
                archive.writestr("__main__.py", probe)
            poison = {
                "PROCESSOR_ARCHITECTURE": "invented",
                "PROCESSOR_ARCHITEW6432": "invented",
                "SAYU_TEST_PRIVATE": "synthetic",
                "HTTPS_PROXY": "synthetic",
            }
            with patch.dict(os.environ, poison):
                child = await adapter(()).spawn(sys.executable, root, root / "data")
            stdout, _ = await asyncio.wait_for(child.communicate(), timeout=20)
        self.assertEqual(child.returncode, 0)
        self.assertEqual(
            json.loads(stdout),
            [native, process, None if process == native else native, False, False],
        )
