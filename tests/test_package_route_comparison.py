import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]
from contracts.inventory.audit_package_init import active_registrations, registration_audit, route_manifest
from contracts.plugins.native_package_contract import MANIFEST_BLOBS, REFERENCE_COMMIT, compare_receipts


def handler():
    raise AssertionError("a route comparison must not run the handler")


class PackageRouteComparisonTests(unittest.TestCase):
    def setUp(self):
        game = SimpleNamespace(name="sample", pm=6, area="ALL", priority=1)
        account = SimpleNamespace(name="private", pm=1, area="DIRECT", priority=2)

        def route(service, prefix):
            return SimpleNamespace(
                sv=service, func=handler, type="fullmatch", keyword="read",
                prefix=prefix, block=True, to_me=False, aside=True,
            )

        routes = [route(game, "a"), route(game, "b")]
        self.compat = SimpleNamespace(_routes=routes, _account_routes=[route(account, "")])
        common = dict(snapshot_sha256="snapshot", requirements_sha256="requirements", machine="AMD64")
        self.native = dict(
            reference=REFERENCE_COMMIT,
            source_verification=dict(verified_blobs=MANIFEST_BLOBS, manifest_blobs=MANIFEST_BLOBS),
            **common, process_result=0, stages=[], entries=[dict(name="game", imported=True)],
            native_registered=dict(services_with_routes=1, handlers=1, expanded_triggers=2),
            package_manifest=route_manifest((game, r) for r in reversed(routes)),
        )
        self.loader = dict(
            **common, worker_sha256="worker", status="imported", modules={"game": None},
            registered=dict(services=2, handlers=1, triggers=3),
            **registration_audit(self.compat),
        )

    def test_active_routes_are_snapshotted_before_shutdown(self):
        self.compat.registration_counts = lambda: dict(self.loader["registered"])
        hooks = [handler]
        runtime = SimpleNamespace(
            before_hooks=[], start_hooks=hooks, shutdown_hooks=[],
            scheduler=SimpleNamespace(get_jobs=lambda: hooks),
        )
        observed = active_registrations(self.compat, runtime)
        hooks.clear()
        self.compat._routes.clear()
        self.compat._account_routes.clear()
        self.assertEqual(observed["package_manifest"], self.native["package_manifest"])
        self.assertEqual(observed["package_routes"]["triggers"], 2)
        self.assertEqual(observed["account_routes"]["triggers"], 1)
        self.assertEqual(observed["lifecycle_registrations"]["jobs"], 1)
        self.assertEqual(observed["lifecycle_registrations"]["start"], 1)

    def compare(self):
        with tempfile.TemporaryDirectory() as tmp:
            left, right = Path(tmp) / "first", Path(tmp) / "second"
            left.write_text(json.dumps({"plugin": self.native}), encoding="utf8")
            right.write_text(json.dumps({"plugin": self.loader}), encoding="utf8")
            return compare_receipts(left, right)["plugin"]

    def test_prefixes_and_private_services_are_counted_separately(self):
        result = self.compare()
        self.assertEqual(result["native_routes"], result["loader_routes"])
        self.assertEqual(result["loader_account_routes"]["triggers"], 1)
        self.assertTrue(result["same_package_manifest"])

    def test_same_totals_do_not_hide_a_changed_permission_or_duplicate(self):
        rows = self.loader["package_manifest"]
        rows[0]["permission"] = 1
        self.assertFalse(self.compare()["same_package_manifest"])
        rows[0] = rows[1].copy()
        self.assertFalse(self.compare()["same_package_manifest"])

    def test_inconsistent_total_rejected(self):
        self.loader["registered"]["triggers"] -= 1
        with self.assertRaisesRegex(ValueError, "inconsistent trigger counts"):
            self.compare()

    def test_same_import_failure_is_not_a_successful_import(self):
        error = dict(name="game", type="ImportError", detail="missing export")
        self.native["entries"][0].update(imported=False, errors=[error])
        self.loader.update(modules={"game": "failed"}, import_errors=[error])
        report = self.compare()
        self.assertTrue(report["same_import_outcomes"])
        self.assertFalse(report["all_modules_imported"])

    def test_platform_specific_resource_roots_require_matching_architecture(self):
        for native, loader in (("", ""), ("AMD64", "ARM64"), ("AMD64", None)):
            with self.subTest(native=native, loader=loader):
                self.native["machine"] = native
                self.loader["machine"] = loader
                with self.assertRaisesRegex(ValueError, "architecture"):
                    self.compare()

    def test_stale_or_partial_native_comparison_rejected(self):
        self.native["reference"] = "older"
        with self.assertRaisesRegex(ValueError, "native revision"):
            self.compare()
        self.native["reference"] = REFERENCE_COMMIT
        self.native["source_verification"]["verified_blobs"] -= 1
        with self.assertRaisesRegex(ValueError, "verification"):
            self.compare()

    def test_no_manifest_cannot_establish_parity(self):
        del self.native["package_manifest"]
        with self.assertRaisesRegex(ValueError, "re-record"):
            self.compare()
