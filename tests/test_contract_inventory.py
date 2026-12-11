import ast
import hashlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from contract_inventory import contract_record, explicit_exports, probes_by_symbol, proof_index, symbols


class ContractInventoryTests(unittest.TestCase):
    def test_shared_symbol_keeps_each_probe_and_its_own_limits(self):
        symbol = "gsuid_core.server.GsServer.cached_import"
        paths = probes_by_symbol()[symbol]
        self.assertEqual(paths, [
            "scripts/native_contract.py",
            "scripts/package_discovery_contract.py",
        ])
        node = ast.parse("def cached_import(): pass").body[0]
        record = contract_record(symbol, "function", node, paths)
        self.assertEqual(record["behavior_probe"], proof_index()[symbol])
        self.assertEqual([row["probe"] for row in record["behavior_samples"]], paths)
        self.assertEqual(len({row["scope_and_gap"] for row in record["behavior_samples"]}), 2)
        self.assertEqual(contract_record(symbol, "overload", node, paths)["behavior_samples"], [])

    def test_implementation_evidence_does_not_verify_each_overload(self):
        source = """
@overload
def image(data: bytes) -> bytes: ...
@typing.overload
def image(data: str) -> bytes: ...
def image(data): return bytes(data)
"""
        rows = [
            contract_record(name, kind, node, "scripts/message_contract.py")
            for name, node, kind in symbols(ast.parse(source).body)
        ]
        self.assertEqual([row["kind"] for row in rows], ["overload", "overload", "FunctionDef"])
        self.assertEqual([row["loader_status"] for row in rows], ["unverified", "unverified", "sampled"])
        self.assertEqual([row["behavior_probe"] for row in rows[:2]], [None, None])

    def test_each_behavior_probe_has_a_runnable_path_and_scope(self):
        root = Path(__file__).resolve().parents[1]
        node = ast.parse("def sample(): pass").body[0]
        for probe in set(proof_index().values()):
            with self.subTest(probe=probe):
                self.assertTrue((root / probe).is_file())
                row = contract_record("sample", "function", node, probe)
                self.assertTrue(row["scope_and_gap"].strip())

    def test_frozen_probe_keeps_packaged_code(self):
        from surface_observation import probe_archive

        with tempfile.TemporaryDirectory() as tmp:
            frozen = Path(tmp) / "worker.pyz"
            with ZipFile(frozen, "w") as original:
                original.writestr("implementation.py", b"identity = 'sealed'")
                original.writestr("game_profile.py", b"OFFLINE = False\n")
            digest = hashlib.sha256(frozen.read_bytes()).hexdigest()
            with self.assertRaises(ValueError):
                probe_archive(frozen, "0" * 64)
            with ZipFile(io.BytesIO(probe_archive(frozen, digest))) as adapted:
                self.assertEqual(adapted.read("implementation.py"), b"identity = 'sealed'")
                policy = {}
                exec(adapted.read("game_profile.py"), policy)
                self.assertTrue(policy["OFFLINE"])
                self.assertFalse(policy["PUBLIC_RESOURCES_ONLY"])
                self.assertEqual(policy["OWNER_WRITES"], ())

    def test_absent_empty_and_named_export_lists(self):
        self.assertIsNone(explicit_exports(ast.parse("from api import Handler")))
        self.assertEqual(explicit_exports(ast.parse("__all__ = []")), frozenset())
        source = "from api import _Handler\n__all__: tuple = ('_Handler',)"
        tree = ast.parse(source)
        exports = explicit_exports(tree)
        self.assertEqual(exports, {"_Handler"})
        self.assertIn("_Handler", [name for name, _, _ in symbols(tree.body, referenced=exports)])

    def test_explicit_private_imports_and_sampled_methods_are_indexed(self):
        source = """
from base import _export
_setting = True
class _Client:
    def _request(self): ...
    def _other(self): ...
    def read(self): ...
"""
        names = {"_export", "_setting", "_Client", "_Client._request"}
        rows = symbols(ast.parse(source).body, referenced=names)
        self.assertEqual({name for name, _, _ in rows}, names | {"_Client.read"})

    def test_conditional_exports_and_declared_protocols_keep_native_provenance(self):
        source = """
try:
    import primary.api as adapter
except ImportError:
    from fallback import adapter
finally:
    ready: bool = True
class Stream:
    def __iter__(self): return self
async def lookup(key: str, *, limit=3) -> int: ...
"""
        entries = list(symbols(ast.parse(source).body))
        exports = [node for name, node, _ in entries if name == "adapter"]
        self.assertEqual([type(n) for n in exports], [ast.Import, ast.ImportFrom])
        self.assertIn("ready", {name for name, _, _ in entries})
        self.assertIn("Stream.__iter__", {name for name, _, _ in entries})
        name, node, kind = entries[-1]
        row = contract_record(name, kind, node, None)
        self.assertEqual(row["native_declaration"], "lookup(key: str, *, limit=3) -> int")
        self.assertEqual(row["loader_status"], "unverified")
        self.assertIsNone(row["behavior_probe"])
