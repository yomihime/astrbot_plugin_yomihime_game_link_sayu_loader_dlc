"""Reproducible build inputs, snapshots and immutable worker bindings."""

import hashlib
import subprocess
import sys
import tempfile
import tomllib
import unittest
import zipfile
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from build_local import archive
from sayu_build import bundle, reference
from sayu_build.environments import prepare_environment, selected
from sayu_build.snapshot import file_digest, pinned_snapshot, safe_name, write_snapshot


class EnvironmentTest(unittest.TestCase):
    def test_changed_dependencies_keep_previous_runtime_runnable(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp)
            lock = profile / "lock.txt"
            executables = []
            for version in ("1", "2"):
                name = f"fixture-{version}.dist-info"
                wheel = profile / f"fixture-{version}-py3-none-any.whl"
                with zipfile.ZipFile(wheel, "w") as bundle:
                    bundle.writestr("fixture.py", f"VERSION = {version!r}")
                    bundle.writestr(
                        f"{name}/METADATA",
                        f"Metadata-Version: 2.1\nName: fixture\nVersion: {version}\n",
                    )
                    bundle.writestr(
                        f"{name}/WHEEL",
                        "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
                    )
                    bundle.writestr(f"{name}/RECORD", "")
                lock.write_text("--no-index\n" + wheel.as_uri(), encoding="ascii")
                exe = prepare_environment(profile, lock)
                self.assertEqual(selected(profile, lock.read_bytes())[0], exe)
                self.assertEqual(prepare_environment(profile, lock), exe)
                executables.append(exe)
            self.assertNotEqual(*executables)
            for exe, expected in zip(executables, (b"1", b"2")):
                self.assertEqual(
                    subprocess.check_output(
                        [
                            str(exe),
                            "-IB",
                            "-c",
                            "from fixture import VERSION; print(VERSION)",
                        ]
                    ).strip(),
                    expected,
                )


class SnapshotTest(unittest.TestCase):
    def test_pin_covers_source_and_assets_and_ignores_worktree(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "checkout"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)

            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), *args])

            git("config", "core.autocrlf", "false")
            (repo / "Game" / "service").mkdir(parents=True)
            sources = {
                "LICENSE": b"license\n",
                "ICON.png": b"root image",
                "Game/__init__.py": b"\n",
                "Game/[probe].py": b"# pinned\n",
                "Game/service/__init__.py": b"some_handler = 1\n",
                "Game/service/asset.bin": bytes(range(256)),
            }
            for name, data in sources.items():
                (repo / name).write_bytes(data)
            sources["README.md"] = b"repo docs"
            (repo / "README.md").write_bytes(sources["README.md"])
            git("add", ".")
            git(
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qm",
                "fixture",
            )
            spec = {
                "directory": repo.name,
                "package": "Game",
                "commit": git("rev-parse", "HEAD").decode().strip(),
            }

            archive = root / "snapshot.zip"
            write_snapshot(repo, spec, archive)
            with zipfile.ZipFile(archive) as bundle:
                self.assertEqual(
                    {n: bundle.read(n) for n in bundle.namelist()},
                    {f"Game/{name}": data for name, data in sources.items()},
                )
            spec["snapshot_sha256"] = file_digest(archive)
            git("config", "core.autocrlf", "true")
            (repo / "Game/__init__.py").write_bytes(b"changed\r\n")
            (repo / "Game/private.txt").write_bytes(b"untracked")
            runtime = root / "runtime"
            cached = pinned_snapshot(root, spec, runtime)
            self.assertEqual(archive.read_bytes(), cached.read_bytes())
            single = dict(spec, source_file="Game/__init__.py")
            with self.assertRaisesRegex(ValueError, "single-file layout"):
                pinned_snapshot(root, single, runtime)
            standalone = root / "single.zip"
            write_snapshot(repo, single, standalone)
            with zipfile.ZipFile(standalone) as bundle:
                self.assertEqual(bundle.namelist(), ["Game.py"])
                self.assertEqual(bundle.read("Game.py"), sources["Game/__init__.py"])
            single["snapshot_sha256"] = file_digest(standalone)
            self.assertEqual(
                pinned_snapshot(root, single, runtime).read_bytes(), standalone.read_bytes()
            )
            with self.assertRaisesRegex(ValueError, "package directory layout"):
                pinned_snapshot(root, dict(spec, snapshot_sha256=single["snapshot_sha256"]), runtime)
            write_snapshot(repo, dict(single, source_file="Game/[probe].py"), standalone)
            with zipfile.ZipFile(standalone) as bundle:
                self.assertEqual(bundle.read("Game.py"), sources["Game/[probe].py"])
            for bad in ("Game", "../Game.py", "Game/private.py"):
                with self.assertRaises(ValueError):
                    write_snapshot(repo, dict(single, source_file=bad), standalone)
            cached.write_bytes(b"corrupt")
            self.assertEqual(
                file_digest(pinned_snapshot(root, spec, runtime)),
                spec["snapshot_sha256"],
            )
            spec["snapshot_sha256"] = hashlib.sha256(b"other pin").hexdigest()
            with self.assertRaisesRegex(ValueError, "digest differs"):
                pinned_snapshot(root, spec, runtime)

    def test_portable_path_names(self):
        self.assertTrue(safe_name("Game/中文图片.png"))
        for bad in (
            "/tmp/file",
            "../other",
            "Game/../file",
            "Game/C:ads",
            "Game/NUL.txt",
            "Game/file. ",
            "Game/a\\b",
            "Game//file",
        ):
            with self.subTest(bad=bad):
                self.assertFalse(safe_name(bad))


class BundleInputsTest(unittest.TestCase):
    def test_read_worker_map_by_name_without_executing_the_runtime(self):
        from contracts.support.runtime_fixture import worker_bindings

        def read(source):
            stream = BytesIO()
            with zipfile.ZipFile(stream, "w") as package:
                package.writestr("packages/sayu_loader/sayu/runtime.py", source)
            with zipfile.ZipFile(stream) as package:
                return worker_bindings(package)

        source = "PLUGINS = {}\nWORKERS = {'example': ('exe', 'worker.pyz')}\nSERVICE_READS = {}\n"
        self.assertEqual(read(source), {"example": ("exe", "worker.pyz")})
        for invalid in ("PLUGINS = {}", source * 2, "WORKERS = []", "WORKERS = dict()"):
            with self.subTest(source=invalid), self.assertRaises(ValueError):
                read(invalid)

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
        contracts = ROOT / "tests/contracts"
        for command in (
            (contracts / "paired.py",),
            (contracts / "integration/check_local.py",),
            (contracts,),
            (contracts, "ai", "command"),
            (contracts, "inventory", "contract_inventory"),
            (contracts, "integration", "core_command", "receiver"),
            (contracts, "integration", "core_command", "restart"),
            (contracts, "media", "published_media", "ledger"),
            (contracts, "media", "published_media", "delivery"),
        ):
            with self.subTest(command=command):
                result = subprocess.run(
                    [sys.executable, "-IB", *command, "--help"],
                    cwd=other,
                    capture_output=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(b"--help", result.stdout)

    def test_paired_runner_lists_cases_and_rejects_an_unverified_worker(self):
        other = Path(self.enterContext(TemporaryDirectory()))
        command = [sys.executable, "-IB", ROOT / "tests/contracts/paired.py"]
        result = subprocess.run(
            [*command, "list"], cwd=other, capture_output=True, timeout=30, check=True
        )
        listed = {line.split("\t")[0] for line in result.stdout.decode().splitlines()[1:]}
        self.assertIn("sdk_ai", listed)
        self.assertIn("scheduler_api", listed)
        worker = other / "worker.pyz"
        worker.write_bytes(b"untrusted")
        output = other / "report.json"
        result = subprocess.run(
            [*command, "run", "scheduler_api", "--worker", worker,
             "--worker-sha256", "0" * 64, "--output", output],
            cwd=other, capture_output=True, timeout=30,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"worker fingerprint mismatch", result.stderr)
        self.assertFalse(output.exists())
