"""Build-time isolation and native source layout for operator-selected plugins."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from plugin_profiles import (  # noqa: E402
    check_route,
    local_lock,
    registry,
    sample_locks,
    select_profiles,
    snapshot_local,
)


class PluginProfiles(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest = json.loads(
            (ROOT / "packages/sayu_loader/yomihime.manifest.json").read_bytes()
        )

    def register(self, route, public=False):
        folder = self.root / "plugins" / route
        folder.mkdir(parents=True)
        (folder / "plugin.json").write_text(
            json.dumps(
                {
                    "package": "Notes",
                    "module_id": route,
                    "public": public,
                    "snapshot_sha256": "a" * 64,
                }
            )
        )

    def test_custom_routes_do_not_inherit_samples_or_other_routes(self):
        self.register("first")
        self.register("second", public=True)
        locks, manifest = select_profiles(
            self.root, self.manifest, plugins=["first", "second"]
        )
        self.assertEqual(manifest["module_order"], ["first", "second"])
        self.assertEqual(
            registry(locks, manifest),
            {
                "first": ("Plugin0Factory", {"direct": "owner"}),
                "second": ("Plugin1Factory", {"direct": "owner", "query": "public"}),
            },
        )
        for module in manifest["modules"]:
            self.assertEqual(module["sources"], [])
            for command in module["commands"]:
                self.assertEqual(command["parameter_mode"], "raw_tail")
        self.assertNotIn("StarRail", json.dumps(manifest))

    def test_explicit_mixed_selection_keeps_sample_policy(self):
        self.register("notes")
        locks, manifest = select_profiles(
            self.root, self.manifest, profiles=["waves"], plugins=["notes"]
        )
        self.assertEqual(manifest["module_order"], ["sayuww", "notes"])
        self.assertEqual(registry(locks, manifest)["waves"][1]["query"], "owner")
        self.assertEqual(locks["waves"], sample_locks()["waves"])
        with self.assertRaises(ValueError):
            select_profiles(self.root, self.manifest)
        with self.assertRaises(ValueError):
            select_profiles(self.root, self.manifest, plugins=["notes", "notes"])

    def test_invalid_routes_and_record_mismatch(self):
        for name in (
            "",
            "help",
            "../elsewhere",
            "sayuww",
            "waves",
            "sayugs",
            "X",
            "foo/bar",
            "nul",
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                check_route(name)
        self.register("notes")
        (self.root / "plugins/notes").rename(self.root / "plugins/other")
        with self.assertRaises(ValueError):
            local_lock(self.root, "other")

    def test_file_upgrade_keeps_old_source_bytes(self):
        file = self.root / "notes.py"
        for content in (b"count = 1\r\n", b"count = 2\n"):
            file.write_bytes(content)
            digest = snapshot_local(file, "Notes", self.root)
            archive = self.root / f"Notes-{digest}.zip"
            self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), digest)
        self.assertEqual(len(list(self.root.glob("*.zip"))), 2)
        with ZipFile(archive) as package:
            self.assertEqual(package.namelist(), ["Notes.py"])
            self.assertEqual(package.read("Notes.py"), file.read_bytes())

    def test_checkout_only_uses_committed_files_and_preserves_subpackages(self):
        repo = self.root / "Notes"
        repo.mkdir()

        def git(*args):
            subprocess.run(
                ["git", "-C", str(repo), "-c", "core.autocrlf=false", *args], check=True
            )

        git("init", "-q")
        entry = repo / "__init__.py"
        entry.write_bytes(b"from . import commands\n")
        (repo / "commands").mkdir()
        (repo / "commands/__init__.py").write_bytes(b"value = 1\n")
        git("add", "--", "__init__.py", "commands")
        git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgSign=false",
            "commit",
            "-qm",
            "Add Notes",
        )
        entry.write_bytes(b"local edit\n")
        (repo / "untracked").write_bytes(b"excluded")
        sha = snapshot_local(repo, repo.name, self.root)
        with ZipFile(self.root / f"Notes-{sha}.zip") as package:
            self.assertEqual(
                package.namelist(), ["Notes/__init__.py", "Notes/commands/__init__.py"]
            )
            self.assertEqual(
                package.read("Notes/__init__.py"), b"from . import commands\n"
            )
        self.assertEqual(entry.read_bytes(), b"local edit\n")
