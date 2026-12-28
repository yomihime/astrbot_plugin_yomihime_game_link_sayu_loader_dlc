import ast
import hashlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]
from contracts.inventory.contract_inventory import (
    annotate_current, check_probe_targets, contract_record, current_probes, explicit_exports,
    import_guards, probes_by_symbol, proof_index, symbols,
)


class ContractInventoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.baseline = probes_by_symbol()
        cls.current = current_probes()

    def test_probe_schema_and_aliases_come_from_the_selected_reference(self):
        from contracts.mys.mys_models_contract import MODULES

        with tempfile.TemporaryDirectory() as temp:
            mys = Path(temp)
            (mys / "models").mkdir()
            (mys / "models" / "item.py").write_text("class Role:\n    uid: str\n")
            (mys / "api.py").write_text("ENDPOINT = 1\n")
            for name in MODULES:
                (mys / f"{name}.py").write_text("from .api import ENDPOINT as PROFILE\n")
            index = probes_by_symbol(mys)
        prefix = "gsuid_core.utils.api.mys."
        self.assertIn(prefix + "models.item.Role.uid", index)
        self.assertIn(prefix + "api.ENDPOINT", index)
        self.assertIn(prefix + "request.PROFILE", index)
        self.assertNotIn(prefix + "request.ENDPOINT", index)
        self.assertNotIn(prefix + "api.EXCHANGE_TOKEN", index)

    def test_default_values_are_distinct_without_retaining_plugin_objects(self):
        from contracts.plugins.author_contract import declaration

        def sample(first, none=None, flags=(), level=0, enabled=False, title="sample-text"):
            pass

        signature = declaration(sample)
        defaults = [entry[-1] for entry in signature["args"]]
        self.assertEqual(defaults[:3], ["required", "none", ["tuple", 0]])
        self.assertNotEqual(defaults[3], defaults[4])
        self.assertNotIn("sample-text", repr(signature))

    def test_public_declarations_include_unused_apis_without_running_plugins(self):
        from unittest.mock import patch

        from contracts.plugins.author_contract import public_declarations

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            modules = {
                "gsuid_core/logger.py": (
                    "class Bound:\n    def emit(self): pass\n"
                    "if TYPE_CHECKING:\n    class Alias: pass\n"
                    "if __name__ == '__main__':\n    def script(): pass\n"
                    "def _private(): pass\nraise AssertionError('executed')\n"
                ),
                "gsuid_core/utils/messages.py": "async def post(): pass\n",
                "gsuid_core/utils/example_test.py": "def test(): pass\n",
                "gsuid_core/webconsole/__init__.py": "def server(): pass\n",
                "packages/gscore-sdk/gscore_sdk/plugin.py": "class Plugin: pass\n",
            }
            for path, source in modules.items():
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(source, encoding="utf8")
            with patch("contracts.inventory.contract_inventory.files", return_value=[root / p for p in modules]):
                self.assertEqual(set(public_declarations(root)), {
                    "gsuid_core.logger.Bound", "gsuid_core.utils.messages.post", "gscore_sdk.plugin.Plugin",
                })

    def test_guards_belong_to_declarations_and_not_names(self):
        tree = ast.parse(
            "if typing.TYPE_CHECKING:\n"
            "    from package import Model\n"
            "else:\n"
            "    Model = factory()\n"
            "if __name__ == '__main__':\n"
            "    class Main:\n"
            "        def run(self): pass\n"
            "if enabled:\n"
            "    ordinary = True\n"
        )
        guards = import_guards(tree)
        self.assertEqual([(name, guards.get(node)) for name, node, _ in symbols(tree.body)], [
            ("Model", "type_checking"), ("Model", None), ("Main", "script_entry"),
            ("Main.run", "script_entry"), ("ordinary", None),
        ])

    def test_sdk_definitions_and_core_reexports_are_distinct(self):
        index = self.current
        self.assertIn("tests/contracts/plugins/sdk_plugin_contract.py", index["gscore_sdk.plugin.Plugin.on_command"])
        self.assertIn("tests/contracts/messaging/message_contract.py", index["gsuid_core.models.Event"])
        self.assertIn("tests/contracts/messaging/bot_identity_contract.py", index["gscore_sdk.wire.messages.Event.__eq__"])
        self.assertNotIn("gsuid_core.models.Event.__eq__", index)

    def test_plugin_guides_resolve_source_names_without_running_examples(self):
        from contracts.inventory.sources import import_examples

        text = (
            "Unfinished example\n"
            "    import gsuid_core.sv as sv\n"
            "    from gsuid_core.bot import (\n"
            "        Bot as B,  # alias\n"
            "        _Bot,\n"
            "    )\n"
            "    raise RuntimeError()\n"
            "    from somewhere_else import Host\n"
            "    from gscore_sdk import Plugin as SDK, Context\n"
            "    import gscore_sdk.plugin as plugin\n"
        )
        self.assertEqual(list(import_examples(text)), [
            ("gsuid_core.sv", 2), ("gsuid_core.bot.Bot", 3), ("gsuid_core.bot._Bot", 3),
            ("gscore_sdk.Plugin", 9), ("gscore_sdk.Context", 9), ("gscore_sdk.plugin", 10),
        ])

    def test_current_refresh_keeps_handler_and_empty_role_comparisons(self):
        index = self.current
        for name in ("utils.cookie_manager.add_ck.get_ck_by_stoken",
                     "utils.cookie_manager.add_ck.refresh_ck_by_uid_list",
                     "buildin_plugins.core_command.user_login.send_refresh_ck_msg"):
            symbol = "gsuid_core." + name
            paths = index[symbol]
            checks = ["tests/contracts/accounts/account_refresh_contract.py", "tests/contracts/mys/mys_domestic_enrollment_contract.py"]
            if name.endswith(".refresh_ck_by_uid_list"):
                checks.insert(0, "tests/contracts/mys/mys_empty_roles_contract.py")
            self.assertEqual(paths, checks)
            record = contract_record(symbol, "AsyncFunctionDef", ast.parse("async def f(): pass").body[0], paths)
            annotate_current(record)
            self.assertEqual([item["probe"] for item in record["behavior_samples"]], paths)
            self.assertIn("rejects", record["behavior_samples"][-2]["scope_and_gap"])

    def test_supervised_recycle_does_not_imply_host_or_shell_control(self):
        index = self.current
        prefix = "gsuid_core.buildin_plugins.core_command.core_restart.restart."
        self.assertEqual(index[prefix + "restart_genshinuid"], ["tests/contracts/runtime/worker_restart_contract.py"])
        self.assertNotIn(prefix + "get_restart_command", index)
        for path in ("app_life", "web_app"):
            self.assertEqual(index["gsuid_core." + path + ".app"], ["tests/contracts/runtime/app_life_contract.py"])

    def test_current_storage_probes_distinguish_backends_and_scopes(self):
        messages = "tests/contracts/messaging/"
        storage = "tests/contracts/storage/"
        history = storage + "delivery_state_contract.py::history_cache"
        traffic = storage + "delivery_state_contract.py::traffic"
        subscribe = messages + "subscribe_contract.py"
        bind = storage + "database_bind_contract.py"
        engine = storage + "database_engine_contract.py"
        db = "utils.database."
        expected = {
            db + "models.Subscribe.send": [messages + "notification_contract.py", subscribe],
            "message_history.manager.HistoryManager.get_before": [subscribe],
            "message_history.hub.HistoryHub.subscribe": [subscribe],
            "message_history.cache.enqueue": [history],
            "message_history.cache.query_messages": [history],
            "message_history.cache.CoreMessageCacheSession.rebuild": [history],
            "global_val.get_global_val": [messages + "message_contract.py", traffic],
            "global_val.rollover_global_val": [traffic],
            db + "global_val_models.CoreDataAnalysis.get_daily_command_totals": [traffic],
            db + "bind.DatabaseBind.write_session": [bind, engine],
            db + "bind.register_plugin_database": [bind, engine],
            db + "startup.prepare_registered_plugin_databases": [bind],
            db + "base_models.Bind.switch_uid_by_game": [
                bind, storage + "orm_contract.py", storage + "orm_reopen_contract.py::orm_plugin",
            ],
            db + "bind.DatabaseBind.override_for_test": [engine],
            db + "base_models.User.mark_invalid": ["tests/contracts/accounts/binding_snapshot_contract.py::stored_user"],
        }
        for name, paths in expected.items():
            with self.subTest(symbol=name):
                self.assertEqual(self.current["gsuid_core." + name], paths)

        for name, definition, scope in (
            ("global_val.get_global_val", "async def f(): pass", "rollover"),
            (db + "bind.DatabaseBind.override_for_test", "def override_for_test(): pass", "scoped in-memory"),
        ):
            with self.subTest(scope=scope):
                symbol = "gsuid_core." + name
                node = ast.parse(definition).body[0]
                row = contract_record(symbol, type(node).__name__, node, self.current[symbol])
                self.assertIn(scope, row["scope_and_gap"])
                self.assertIn(scope, row["behavior_samples"][-1]["scope_and_gap"])

    def test_current_probes_keep_model_ownership_and_distinct_routing_constraints(self):
        index = self.current
        model = "gsuid_core.utils.database."
        self.assertIn("tests/contracts/storage/orm_contract.py", index[model + "_legacy_mihoyo_models.GsUID.uid_exist"])
        self.assertNotIn(model + "models.GsUID.uid_exist", index)
        self.assertIn("tests/contracts/accounts/binding_snapshot_contract.py", index[model + "base_models.Bind.get_uid_by_game"])
        self.assertIn("tests/contracts/services/public_api_contract.py", index["gsuid_core.utils.api.ambr.request.get_ambr_icon"])
        symbol = "gsuid_core.sv.Plugins.set"
        node = ast.parse("def set(): pass").body[0]
        row = contract_record(symbol, "FunctionDef", node, index[symbol])
        annotate_current(row)
        samples = {e["probe"]: e["scope_and_gap"] for e in row["behavior_samples"]}
        self.assertIn("tests/contracts/services/service_contract.py", samples)
        self.assertIn("revocation", samples["tests/contracts/messaging/sv_routing_contract.py"])

    def test_request_alias_identity_does_not_imply_endpoint_execution(self):
        symbol = "gsuid_core.utils.api.mys.request.probe_alias"
        self.assertNotIn(symbol, self.current)
        index = current_probes(request_imports={"request": {"probe_alias": ["api", "PROBE"]}})
        self.assertEqual(index[symbol], ["tests/contracts/mys/mys_request_types_contract.py"])
        self.assertNotIn("gsuid_core.utils.api.mys.api.PROBE", index)
        node = ast.parse("from .api import PROBE as probe_alias").body[0]
        row = contract_record(symbol, "import", node, index[symbol])
        annotate_current(row)
        self.assertIn("identity", row["scope_and_gap"])
        self.assertIn("does not authorize", row["scope_and_gap"])

    def test_current_account_probe_distinguishes_internal_validation_from_export(self):
        index = self.current
        for name, status in (("_deal_ck", "internal_only"), ("deal_ck", "sampled")):
            symbol = "gsuid_core.utils.cookie_manager.add_ck." + name
            node = ast.parse(f"async def {name}(): pass").body[0]
            row = contract_record(symbol, "AsyncFunctionDef", node, index[symbol])
            annotate_current(row)
            self.assertEqual(row["loader_status"], status)
            self.assertIn("0.13.0", row["scope_and_gap"])
        self.assertNotIn("gsuid_core.utils.api.mys.account_request.AccountMysApi.check_qrcode", index)

    def test_inherited_binding_operations_link_to_the_defining_classes(self):
        index = self.baseline
        base = "gsuid_core.utils.database.base_models."
        for method in ("Bind.get_uid_by_game", "BaseModel.select_data", "BaseBotIDModel.update_data_by_uid_without_bot_id"):
            self.assertIn("tests/contracts/accounts/binding_contract.py", index[base + method])
        self.assertIn("tests/contracts/storage/orm_contract.py", index[base + "BaseBotIDModel.update_data_by_uid_without_bot_id"])
        self.assertFalse(any(name.startswith("gsuid_core.utils.database.models.GsBind.") for name in index))

    def test_reject_behavior_evidence_with_no_matching_implementation(self):
        probes = {"Base.read": ["sample.py"]}
        check_probe_targets(probes, {"Base.read"})
        with self.assertRaisesRegex(ValueError, "Base.read"):
            check_probe_targets(probes, {"Child.read"})

    def test_shared_symbol_keeps_each_probe_and_its_own_limits(self):
        symbol = "gsuid_core.server.GsServer.cached_import"
        paths = self.baseline[symbol]
        self.assertEqual(paths, [
            "tests/contracts/support/native_contract.py",
            "tests/contracts/plugins/package_discovery_contract.py",
        ])
        node = ast.parse("def cached_import(): pass").body[0]
        record = contract_record(symbol, "function", node, paths)
        self.assertEqual(record["behavior_probe"], proof_index()[symbol])
        self.assertEqual([row["probe"] for row in record["behavior_samples"]], paths)
        self.assertEqual(len({row["scope_and_gap"] for row in record["behavior_samples"]}), 2)
        self.assertEqual(contract_record(symbol, "overload", node, paths)["behavior_samples"], [])

    def test_owner_refresh_evidence_distinguishes_both_issuers_and_local_checks(self):
        index = self.baseline
        for name in (
            "utils.cookie_manager.add_ck.get_ck_by_stoken",
            "utils.cookie_manager.add_ck.refresh_ck_by_uid_list",
            "buildin_plugins.core_command.user_login.send_refresh_ck_msg",
        ):
            paths = index["gsuid_core." + name]
            self.assertIn("tests/contracts/accounts/account_refresh_contract.py", paths)
            self.assertIn("tests/contracts/mys/mys_multi_exchange_contract.py", paths)
            self.assertIn("tests/contracts/mys/mys_domestic_enrollment_contract.py", paths)
        for region_method, comparison in (
            ("get_cookie_token_by_stoken_cn", "mys_domestic_enrollment_contract"),
            ("get_all_token_by_stoken_os", "mys_multi_exchange_contract"),
        ):
            paths = index["gsuid_core.utils.api.mys.account_request.AccountMysApi." + region_method]
            self.assertIn("tests/contracts/mys/mys_exchange_arguments_contract.py", paths)
            self.assertIn(f"tests/contracts/mys/{comparison}.py", paths)

    def test_implementation_evidence_does_not_verify_each_overload(self):
        source = """
@overload
def image(data: bytes) -> bytes: ...
@typing.overload
def image(data: str) -> bytes: ...
def image(data): return bytes(data)
"""
        rows = [
            contract_record(name, kind, node, "tests/contracts/messaging/message_contract.py")
            for name, node, kind in symbols(ast.parse(source).body)
        ]
        self.assertEqual([row["kind"] for row in rows], ["overload", "overload", "FunctionDef"])
        self.assertEqual([row["loader_status"] for row in rows], ["unverified", "unverified", "sampled"])
        self.assertEqual([row["behavior_probe"] for row in rows[:2]], [None, None])

    def test_each_behavior_probe_has_a_runnable_path_and_scope(self):
        node = ast.parse("def sample(): pass").body[0]
        for version, index in (("baseline", self.baseline), ("current", self.current)):
            paths = sorted({target for probes in index.values() for target in probes})
            row = contract_record("sample", "FunctionDef", node, paths)
            samples = row["behavior_samples"]
            self.assertEqual(len(samples), len(paths))
            for target, sample in zip(paths, samples, strict=True):
                with self.subTest(reference=version, target=target):
                    path, _, case = target.partition("::")
                    self.assertEqual((sample["probe"], sample.get("scenario", "")), (path, case))
                    self.assertTrue((ROOT / path).is_file())
                    self.assertTrue(sample["scope_and_gap"].strip())
                    single = contract_record("sample", "function", node, target)
                    self.assertEqual(single["scope_and_gap"], sample["scope_and_gap"])

    def test_frozen_probe_keeps_packaged_code(self):
        from contracts.runtime.surface_observation import probe_archive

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
