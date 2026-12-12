import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from audit_package_init import registration_audit, route_manifest
from native_package_contract import compare_receipts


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
        compat = SimpleNamespace(_routes=routes, _account_routes=[route(account, "")])
        common = dict(snapshot_sha256="snapshot", requirements_sha256="requirements")
        self.native = dict(
            **common, process_result=0, stages=[], entries=[dict(name="game", imported=True)],
            native_registered=dict(services_with_routes=1, handlers=1, expanded_triggers=2),
            package_manifest=route_manifest((game, r) for r in reversed(routes)),
        )
        self.loader = dict(
            **common, status="imported", modules={"game": None},
            registered=dict(services=2, handlers=1, triggers=3),
            **registration_audit(compat),
        )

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

    def test_no_manifest_cannot_establish_parity(self):
        del self.native["package_manifest"]
        with self.assertRaisesRegex(ValueError, "re-record"):
            self.compare()
