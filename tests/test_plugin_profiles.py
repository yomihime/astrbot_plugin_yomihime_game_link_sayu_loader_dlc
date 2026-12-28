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

from sayu_build.plugin_profiles import (  # noqa: E402
    check_route,
    enable_account_apis,
    enable_local_ai_tools,
    enable_mcp_vaults,
    enable_notifications,
    local_lock,
    registry,
    sample_locks,
    select_profiles,
)
from sayu_build.snapshot import snapshot_local  # noqa: E402
from sayu_build.worker_policy import upload_policy  # noqa: E402
from sayu_build.service_reads import declare_service_reads  # noqa: E402


class PluginProfiles(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest = json.loads(
            (ROOT / "packages/sayu_loader/yomihime.manifest.json").read_bytes()
        )

    def test_dashboard_logo_is_in_the_release_inventory(self):
        from build_local import assemble_payload

        self.register("notes")
        locks, manifest = select_profiles(self.root, self.manifest, plugins=["notes"])
        payload = assemble_payload({}, registry(locks, manifest), manifest, locks, True)
        logo = payload["logo.png"]
        self.assertEqual(logo, (ROOT / "logo.png").read_bytes())
        self.assertEqual(logo[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(int.from_bytes(logo[16:20], "big"), 256)
        self.assertEqual(int.from_bytes(logo[20:24], "big"), 256)
        self.assertEqual(logo[25], 6)  # RGBA
        inventory = json.loads(payload["release.json"])["files"]
        self.assertIn(
            {"path": "logo.png", "size": len(logo), "sha256": hashlib.sha256(logo).hexdigest()},
            inventory,
        )

    def test_process_index_requires_runtime_confirmation_and_covers_duplicate_names(self):
        from build_local import process_candidates

        self.assertIsNone(process_candidates(None))
        source = self.root / "plugin.zip"
        with ZipFile(source, "w") as out:
            out.writestr("tools/a.py", "def square(x): return x*x")
            out.writestr("tools/readme.txt", "to_process")
        self.assertEqual(process_candidates(source), ())
        with ZipFile(source, "a") as out:
            out.writestr("tools/sub/a.py", "# to_process")
            out.writestr("tools/b.py", "from gsuid_core.pool import to_process as submit")
            out.writestr("tools/sub/b.py", "pool.to_process(work)")
        self.assertEqual(process_candidates(source), ("a.py", "b.py"))

    def register(self, route, public=False, *, account=None):
        folder = self.root / "plugins" / route
        folder.mkdir(parents=True)
        (folder / "plugin.json").write_text(
            json.dumps(
                {
                    "package": "Notes",
                    "module_id": route,
                    "public": public,
                    **({"account": account} if account is not None else {}),
                    "snapshot_sha256": "a" * 64,
                }
            )
        )

    def test_read_service_is_private_declared_and_dependency_only(self):
        self.register("one", public=True, account=True)
        self.register("two")
        locks, manifest = select_profiles(self.root, self.manifest, plugins=("one", "two"))
        bindings = declare_service_reads(locks, manifest, ["one=two:Docs:lookup"])
        operation, = bindings
        self.assertEqual(bindings[operation], ("one", "two", "Docs", "lookup"))
        caller, provider = manifest["modules"]
        direct, account, query = caller["capabilities"]
        self.assertEqual(direct["required_capabilities"], [
            {"module_id": "sayu_loader/two", "capability_id": operation},
        ])
        self.assertNotIn("required_capabilities", query)
        self.assertNotIn("required_capabilities", account)
        self.assertEqual(locks["two"]["service_exports"], {operation: ("Docs", "lookup")})
        self.assertNotIn("service_exports", locks["one"])
        self.assertEqual([x["capability_id"] for x in provider["commands"]], ["direct"])
        grant = provider["capabilities"][-1]
        self.assertEqual((grant["capability_id"], grant["effect"], grant["privacy_floor"]),
                         (operation, "read_only", "owner"))

    def test_invalid_service_bindings_dont_mutate_the_manifest(self):
        self.register("one")
        self.register("two")
        self.register("three")
        locks, manifest = select_profiles(self.root, self.manifest, plugins=("one", "two", "three"))
        valid = "one=two:Docs:lookup"
        for declarations in (
            [valid, "bad"], ["one=unknown:Docs:lookup"], [valid, valid],
            [valid, "two=one:Other:other"], ["one=one:Docs:lookup"],
            [valid, "one=three:Docs:lookup"], [valid, "two=three:Docs:other", "three=one:Third:third"],
        ):
            with self.subTest(declarations=declarations), self.assertRaises(ValueError):
                declare_service_reads(locks, manifest, declarations)
            self.assertNotIn("service_exports", str(locks))
            self.assertNotIn("required_capabilities", str(manifest["modules"]))

    def test_local_tools_are_scoped_to_selected_offline_plugins(self):
        self.register("one")
        self.register("two")
        locks, _ = select_profiles(self.root, self.manifest, plugins=["one", "two"])
        for routes, offline in ((["one"], False), (["missing"], True), (["two", "two"], True)):
            with self.assertRaises(ValueError):
                enable_local_ai_tools(locks, routes, offline=offline)
        enable_local_ai_tools(locks, ["two"], offline=True)
        self.assertTrue(locks["two"]["local_ai_tools"])
        self.assertNotIn("local_ai_tools", locks["one"])
        record = self.root / "plugins/two/plugin.json"
        record.write_text(json.dumps(dict(json.loads(record.read_bytes()), local_ai_tools=True)))
        with self.assertRaises(ValueError):
            local_lock(self.root, "two")

    def test_mcp_vault_is_a_build_time_grant_for_one_private_local_route(self):
        self.register("first")
        self.register("second", account=True)
        locks, manifest = select_profiles(self.root, self.manifest, plugins=["first", "second"])
        for selection in (["first"], ["unknown"], ["second", "second"]):
            with self.assertRaises(ValueError):
                enable_mcp_vaults(locks, manifest, selection)
        enable_mcp_vaults(locks, manifest, ["second"])
        self.assertTrue(locks["second"]["mcp_vault"])
        self.assertNotIn("mcp_vault", locks["first"])
        self.assertNotIn("mcp_vault", local_lock(self.root, "second"))
        record = self.root / "plugins/second/plugin.json"
        record.write_text(json.dumps(dict(json.loads(record.read_bytes()), mcp_vault=True)))
        with self.assertRaises(ValueError):
            local_lock(self.root, "second")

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

    def test_only_explicit_private_account_and_consent_commands(self):
        self.register("basic")
        self.register("private", account=True)
        self.register("shared", public=True)
        locks, manifest = select_profiles(
            self.root, self.manifest, plugins=["basic", "private", "shared"]
        )
        for selection in (["missing"], ["basic", "basic"]):
            with self.assertRaises(ValueError):
                enable_notifications(manifest, selection)
        enable_notifications(manifest, ["private", "shared"])
        handlers = registry(locks, manifest)
        self.assertEqual(handlers["basic"][1], {"direct": "owner"})
        self.assertEqual(handlers["private"][1], {
            "direct": "owner", "account": "owner", "notify": "owner",
        })
        self.assertEqual(handlers["shared"][1], {
            "direct": "owner", "query": "public", "notify": "owner", "notify_group": "public",
        })
        for module in manifest["modules"]:
            self.assertEqual(module["sources"], [])
            self.assertTrue(all(
                item["invocation_policy"] == "command_only" and item["effect"] == "write"
                for item in module["capabilities"]
            ))
        self.register("implicit", account=1)
        with self.assertRaises(ValueError):
            local_lock(self.root, "implicit")

    def test_account_api_catalog_is_scoped_to_selected_private_operation(self):
        from build_local import assemble_payload

        self.register("notes", public=True, account=True)
        self.register("calendar", account=True)
        locks, manifest = select_profiles(
            self.root, self.manifest, plugins=["notes", "calendar"]
        )
        enable_account_apis(
            locks, manifest, self.manifest, ["notes=hkrpg", "notes=hk4e"]
        )
        notes, calendar = manifest["modules"]
        self.assertEqual(calendar["sources"], [])
        self.assertNotIn("player_policies", locks["calendar"])
        self.assertEqual(locks["notes"]["player_policies"], ("sayugs", "sayusr"))
        ids = [s["source_id"] for s in notes["sources"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue({"sayu_gs_ledger_cn", "sayu_sr_ledger", "sayu_player_os"} <= set(ids))
        self.assertNotIn("sayu_waves_roles", ids)
        self.assertTrue(all(s["authorization_only"] is True for s in notes["sources"]))
        for cap in notes["capabilities"]:
            if cap["capability_id"] == "account":
                self.assertEqual(cap["required_sources"], ids)
            else:
                self.assertNotIn("required_sources", cap)
        payload = assemble_payload({}, registry(locks, manifest), manifest, locks, True)
        scope = {}
        exec(payload["packages/sayu_loader/sayu/runtime.py"], scope)
        self.assertEqual(scope["PLAYER_POLICIES"], {"notes": ("sayugs", "sayusr")})

    def test_account_api_rejects_implicit_or_unrelated_grants(self):
        self.register("local", account=True)
        self.register("plain")
        for options in (
            ["plain=hk4e"], ["other=hk4e"], ["local=all"], ["local"],
            ["starrail=hkrpg"], ["local=hk4e", "local=hk4e"],
        ):
            locks, manifest = select_profiles(
                self.root, self.manifest, profiles=["starrail"], plugins=["plain", "local"]
            )
            with self.subTest(options=options), self.assertRaises(ValueError):
                enable_account_apis(locks, manifest, self.manifest, options)
        for module in self.manifest["modules"]:
            for source in module["sources"]:
                if source["source_id"] == "sayu_player_cn":
                    source["authorization_only"] = False
        with self.assertRaises(ValueError):
            enable_account_apis(locks, manifest, self.manifest, ["local=hkrpg"])
        path = self.root / "plugins/local/plugin.json"
        record = json.loads(path.read_bytes())
        for field in ("player_policies", "role_session_writeback", "player_api"):
            path.write_text(json.dumps({**record, field: ["sayugs"]}))
            with self.assertRaises(ValueError):
                local_lock(self.root, "local")

    def test_upload_policy_is_per_module_and_does_not_accept_credentials(self):
        path = self.root / "grants.json"
        grant = {"provider": "custom", "endpoint": "https://images.example/send", "operations": ["upload"]}
        options = {"offline": False, "public_resources_only": False}
        value = {"first": [grant]}
        path.write_text(json.dumps(value))
        self.assertEqual(upload_policy(None, ["first"], **options), {})
        self.assertEqual(upload_policy(path, ["first", "other"], **options), value)
        for mode in options:
            with self.assertRaises(ValueError):
                upload_policy(path, ["first"], **(options | {mode: True}))
        for rejected in (
            '{"first":[],"first":[]}', '{"other":[]}', '{"first":[]}',
            json.dumps({"first": [grant | {"secret": "forbidden"}]}),
            json.dumps({"first": [grant | {"endpoint": "https://name@images.example/send"}]}),
            json.dumps({"first": [grant, grant]}),
        ):
            path.write_text(rejected)
            with self.assertRaises(ValueError):
                upload_policy(path, ["first"], **options)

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
