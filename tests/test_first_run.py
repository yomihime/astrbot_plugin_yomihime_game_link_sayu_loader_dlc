"""Offline contracts for an AstrBot installation and its private state."""

import errno
from hashlib import sha256
from importlib import import_module
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT.parent), str(ROOT), str(ROOT / "scripts"), *sys.path]):
    installer = import_module(ROOT.name + ".installer")
    import provision
    from build_local import MANIFEST
    from build_release import installation
    from sayu_build import downloads
    from sayu_build.environments import python_path
    from sayu_build.snapshot import zip_entry

activation = installer.activation


class FirstRunTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_same_verified_inputs_from_archive_and_checkout(self):
        host = {MANIFEST: (ROOT / MANIFEST).read_bytes()}
        tools = {"worker/a.py": b"pass", "scripts/provision.py": b"pass"}
        identities = set()
        for packed in (False, True):
            with self.subTest(packed=packed):
                base = self.home / str(packed)
                package = installation(host, tools, packed=packed)
                if not packed:
                    package.update(tools)
                for name, content in package.items():
                    path = base / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content)
                stage = base / "stage"
                release, identity = installer.stage_inputs(base, stage)
                self.assertEqual(activation.release_id(base), release)
                identities.add(identity)
                self.assertEqual({n: (stage / n).read_bytes() for n in tools}, tools)
                target = base / ("worker-sources.zip" if packed else "worker/a.py")
                target.write_bytes(b"changed")
                with self.assertRaises(ValueError):
                    installer.stage_inputs(base, base / "retry")
        self.assertEqual(len(identities), 1)

    def test_refused_setup_cannot_publish_or_keep_a_stale_activation(self):
        activation.publish(self.home, "old", "previous", {"Notes": {}})
        config = {"plugins": [], "allow_network": False}
        cache = self.home / "cache"
        with (
            patch.object(activation, "windows_cache", return_value=cache),
            self.assertRaisesRegex(installer.SetupError, "config"),
        ):
            installer._prepare(ROOT, self.home, config, "new", threading.Event())
        self.assertFalse(activation.active_file(self.home).exists())
        self.assertEqual(list(cache.iterdir()), [])
        self.assertFalse(list(self.home.glob("setup-*")))

    def test_path_failure_is_distinct_from_integrity_and_network_errors(self):
        win_error = OSError()
        win_error.winerror = 206
        for error, expected in (
            (win_error, True),
            (OSError(errno.ENAMETOOLONG, "too long"), True),
            (FileNotFoundError(errno.ENOENT, "missing", "input.py"), False),
            (subprocess.CalledProcessError(1, "pip", stderr=b"HINT: /enable-long-paths"), True),
            (subprocess.CalledProcessError(1, "pip", stderr=b"no matching distribution"), False),
        ):
            with self.subTest(error=error):
                self.assertEqual(provision.path_failure(error), expected)
        with (
            patch.object(activation, "windows_cache", return_value=self.home),
            patch.object(installer, "stage_inputs", side_effect=win_error),
            self.assertRaisesRegex(installer.SetupError, "path"),
        ):
            installer._prepare(ROOT, self.home, {}, "new", threading.Event())

    @unittest.skipUnless(os.name == "nt", "Windows paths")
    def test_windows_paths_count_utf16_and_keep_unc_share_names(self):
        for size in (259, 260):
            name = "C:\\" + "\U0001f30d" + "a" * (size - 5)
            error = FileNotFoundError(errno.ENOENT, "missing", name)
            self.assertEqual(activation.path_too_long(error), size == 260)
        unc = r"\\server\share\path"
        extended = r"\\?\UNC\server\share\path"
        self.assertEqual(activation.native_path(unc), extended)
        self.assertEqual(activation.native_path(extended), extended)
        with patch.object(os, "environ", {"LOCALAPPDATA": str(self.home)}):
            self.assertEqual(activation.windows_cache(), self.home / "YGL/Sayu")
        with patch.object(os, "environ", {"LOCALAPPDATA": "relative"}), self.assertRaises(OSError):
            activation.windows_cache()

    def test_only_explicit_valid_unique_plugins(self):
        for names in ([], "a", ["a", "A"], ["../A"], [0], ["a/b"], ["CON"]):
            with self.subTest(names=names), patch.object(provision, "ROOT", self.home):
                with self.assertRaises(ValueError):
                    provision.provision(self.home, {"plugins": names, "offline": True})

    def test_configured_source_is_unambiguous_and_changes_invalidate_the_snapshot(self):
        source = self.home / "Notes"
        source.mkdir()
        (source / "__init__.py").write_bytes(b"pass")
        (source / "asset.txt").write_bytes(b"v1")
        for folder in (".git", ".venv", "__pycache__"):
            (source / folder).mkdir()
            (source / folder / "private").write_bytes(b"private")
        runtime = self.home / "runtime"

        def select():
            return provision.local_source("Notes", self.home, runtime)

        first, default = select()
        self.assertEqual(default, provision.DEFAULT_REQUIREMENTS)
        with ZipFile(runtime / f"Notes-{first['snapshot_sha256']}.zip") as snapshot:
            self.assertEqual(snapshot.namelist(), ["Notes/__init__.py", "Notes/asset.txt"])
        (source / "asset.txt").write_bytes(b"v2")
        custom = self.home / "Notes.requirements.txt"
        custom.write_bytes(default.read_bytes())
        second, required = select()
        self.assertEqual(required, custom)
        self.assertNotEqual(first["snapshot_sha256"], second["snapshot_sha256"])
        (self.home / "Notes.py").touch()
        with self.assertRaises(ValueError):
            select()

    def test_plugin_requirements_are_package_pins_only(self):
        base = provision.DEFAULT_REQUIREMENTS.read_bytes()
        provision.check_requirements(base)
        for extra in (b"--flag==1", b"-r other.txt", b"p>=1", b"gsuid_core==1"):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                provision.check_requirements(base.rstrip() + b"\n" + extra)

    def test_only_verified_snapshot_is_published_and_reused(self):
        def archive(name):
            stream = BytesIO()
            with ZipFile(stream, "w") as out:
                out.writestr(zip_entry(name), b"pass")
            stream.seek(0)
            return stream

        expected = sha256(archive("Demo/__init__.py").getvalue()).hexdigest()
        spec = dict(package="Demo", repository="owner/Demo", commit="abc", snapshot_sha256=expected)
        for path in ("Demo-abc/../escaped", "wrong-root/file.py", "Demo-abc/changed.py"):
            with (
                self.subTest(path=path),
                patch.object(downloads, "urlopen", return_value=archive(path)),
            ):
                with self.assertRaises(ValueError):
                    downloads.download_sample(spec, self.home)
                self.assertFalse(list(self.home.iterdir()))
        with patch.object(
            downloads, "urlopen", return_value=archive("Demo-abc/__init__.py")
        ) as fetch:
            saved = downloads.download_sample(spec, self.home)
            self.assertEqual(saved, downloads.download_sample(spec, self.home))
            fetch.assert_called_once()

    def test_only_current_owner_may_retire_and_only_matching_release_may_start(self):
        env = self.home / "profiles/Notes/env-demo"
        exe = python_path(env)
        exe.parent.mkdir(parents=True)
        exe.touch()
        lock = env / "requirements.txt"
        lock.write_bytes(b"one==1")
        digest = sha256(lock.read_bytes()).hexdigest()
        entry = dict(
            environment=env.name,
            package="Notes",
            worker="1" * 64,
            snapshot="2" * 64,
            requirements=digest,
        )
        activation.publish(self.home, "v1", "old", {"Notes": entry})
        activation.publish(self.home, "v2", "new", {"Notes": entry})
        activation.retire(self.home, "old")
        with self.assertRaises(ValueError):
            activation.bindings(self.home, "v1")
        binding = activation.bindings(self.home, "v2")["Notes"]
        self.assertEqual(binding[0], activation.native_path(exe))
        lock.write_bytes(b"two==2")
        with self.assertRaises(ValueError):
            activation.bindings(self.home, "v2")
        activation.retire(self.home, "new")
        self.assertFalse(activation.active_file(self.home).exists())

    def test_cancel_closes_the_entire_install_process_tree(self):
        # The grandchild holds the pipe after its parent exits. EOF proves
        # cancellation also reached the process that would be running pip.
        env = os.environ.copy()
        exe = installer.launch_interpreter(sys.executable, env)
        child = "import time; print('ready', flush=True); time.sleep(6)"
        helper = (
            "import subprocess, sys\n"
            "assert sys.stdin.buffer.read(1) == b'1'\n"
            f"subprocess.run([sys.executable, '-IB', '-c', {child!r}], stdout=sys.stdout)"
        )
        with subprocess.Popen(
            [exe, "-IB", "-c", helper],
            cwd=self.home,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            start_new_session=os.name != "nt",
        ) as process:
            with installer._own_tree(process):
                self.assertEqual(process.stdout.readline().strip(), b"ready")
            process.stdin = None
            self.assertEqual(process.communicate(timeout=2)[0], b"")

    def test_cancel_only_reclaims_unpublished_environment(self):
        with patch.object(activation, "windows_cache", return_value=self.home / "cache"):
            for layout in ("profile", "local"):
                directory = activation.environment_root(self.home, "Notes", layout)
                old, new = directory / "env-old", directory / "env-new"
                old.mkdir(parents=True)
                new.mkdir()
                (directory / "environment.json").write_text(json.dumps({"environment": old.name}))
                for env in (old, new):
                    marker = ["Notes", env.name] + (["local"] if layout == "local" else [])
                    (self.home / "creating.json").write_text(json.dumps(marker))
                    installer._discard_pending(self.home, self.home)
                self.assertTrue(old.exists())
                self.assertFalse(new.exists())

    def test_short_environment_is_bound_to_one_install_and_keeps_the_profile(self):
        self.enterContext(patch.object(activation, "windows_cache", return_value=self.home / "cache"))
        data = self.home / ("instance" * 8)
        data.mkdir()
        depot = activation.environment_root(data, "Notes", "local")
        for other, name in ((data, "Other"), (self.home, "Notes")):
            self.assertNotEqual(depot, activation.environment_root(other, name, "local"))
        private = depot / "env-test"
        exe = python_path(private)
        exe.parent.mkdir(parents=True)
        exe.touch()
        (private / "requirements.txt").write_bytes(b"pkg==1")
        entry = dict(
            environment=private.name, layout="local", package="Notes",
            worker="1" * 64, snapshot="2" * 64, requirements=sha256(b"pkg==1").hexdigest(),
        )
        activation.publish(data, "v1", "owner", {"Notes": entry})
        binding = activation.bindings(data, "v1")["Notes"]
        self.assertEqual(binding[0], activation.native_path(exe))
        self.assertEqual(binding[-1], str(data / "profiles/Notes/data"))
        for invalid in (str(depot), "../other", None):
            entry["layout"] = invalid
            activation.publish(data, "v1", "owner", {"Notes": entry})
            with self.assertRaises(ValueError):
                activation.bindings(data, "v1")

    def test_prepare_lock_is_exclusive_and_released_on_failure(self):
        with self.assertRaises(installer.SetupError), installer._exclusive(self.home):
            with installer._exclusive(self.home):
                self.fail("two simultaneous preparations")
        with installer._exclusive(self.home):
            pass
