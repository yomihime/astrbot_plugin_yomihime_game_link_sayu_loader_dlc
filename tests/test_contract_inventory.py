import ast
import hashlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from contract_inventory import (
    annotate_current, check_probe_targets, contract_record, current_probes, explicit_exports,
    import_guards, probes_by_symbol, proof_index, symbols,
)


class ContractInventoryTests(unittest.TestCase):
    def test_default_values_are_distinct_without_retaining_plugin_objects(self):
        from author_contract import declaration

        def sample(first, none=None, flags=(), level=0, enabled=False, title="sample-text"):
            pass

        signature = declaration(sample)
        defaults = [entry[-1] for entry in signature["args"]]
        self.assertEqual(defaults[:3], ["required", "none", ["tuple", 0]])
        self.assertNotEqual(defaults[3], defaults[4])
        self.assertNotIn("sample-text", repr(signature))

    def test_public_declarations_include_unused_apis_without_running_plugins(self):
        from unittest.mock import patch

        from author_contract import public_declarations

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
            with patch("contract_inventory.files", return_value=[root / p for p in modules]):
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
        index = current_probes()
        self.assertIn("scripts/sdk_plugin_contract.py", index["gscore_sdk.plugin.Plugin.on_command"])
        self.assertIn("scripts/message_contract.py", index["gsuid_core.models.Event"])
        self.assertIn("scripts/bot_identity_contract.py", index["gscore_sdk.wire.messages.Event.__eq__"])
        self.assertNotIn("gsuid_core.models.Event.__eq__", index)

    def test_all_current_probes_have_a_scope(self):
        paths = sorted({path for probes in current_probes().values() for path in probes})
        node = ast.parse("def f(): pass").body[0]
        row = contract_record("gsuid_core.probe", "FunctionDef", node, paths)
        self.assertEqual(len(row["behavior_samples"]), len(paths))
        for item in row["behavior_samples"]:
            self.assertTrue(item["scope_and_gap"].strip(), item["probe"])

    def test_plugin_guides_resolve_source_names_without_running_examples(self):
        from plugin_documents import import_examples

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
        index = current_probes()
        for name in ("utils.cookie_manager.add_ck.get_ck_by_stoken",
                     "utils.cookie_manager.add_ck.refresh_ck_by_uid_list",
                     "buildin_plugins.core_command.user_login.send_refresh_ck_msg"):
            symbol = "gsuid_core." + name
            paths = index[symbol]
            checks = ["scripts/account_refresh_contract.py", "scripts/mys_domestic_enrollment_contract.py"]
            if name.endswith(".refresh_ck_by_uid_list"):
                checks.insert(0, "scripts/mys_empty_roles_contract.py")
            self.assertEqual(paths, checks)
            record = contract_record(symbol, "AsyncFunctionDef", ast.parse("async def f(): pass").body[0], paths)
            annotate_current(record)
            self.assertEqual([item["probe"] for item in record["behavior_samples"]], paths)
            self.assertIn("rejects", record["behavior_samples"][-2]["scope_and_gap"])

    def test_supervised_recycle_does_not_imply_host_or_shell_control(self):
        index = current_probes()
        prefix = "gsuid_core.buildin_plugins.core_command.core_restart.restart."
        self.assertEqual(index[prefix + "restart_genshinuid"], ["scripts/worker_restart_contract.py"])
        self.assertNotIn(prefix + "get_restart_command", index)
        for path in ("app_life", "web_app"):
            self.assertEqual(index["gsuid_core." + path + ".app"], ["scripts/app_life_contract.py"])

    def test_persistent_cache_has_its_own_probe_separate_from_in_memory_delivery(self):
        index = current_probes()
        self.assertEqual(index["gsuid_core.utils.database.models.Subscribe.send"],
                         ["scripts/notification_contract.py", "scripts/subscribe_contract.py"])
        for name in ("message_history.manager.HistoryManager.get_before",
                     "message_history.hub.HistoryHub.subscribe"):
            self.assertEqual(index["gsuid_core." + name], ["scripts/subscribe_contract.py"])
        for name in ("enqueue", "query_messages", "CoreMessageCacheSession.rebuild"):
            self.assertEqual(index["gsuid_core.message_history.cache." + name], ["scripts/history_cache_contract.py"])

    def test_counter_queries_distinguish_memory_and_persistent_storage(self):
        probes = current_probes()
        traffic = "scripts/traffic_contract.py"
        self.assertEqual(probes["gsuid_core.global_val.get_global_val"], ["scripts/message_contract.py", traffic])
        self.assertEqual(probes["gsuid_core.global_val.rollover_global_val"], [traffic])
        symbol = "gsuid_core.global_val.get_global_val"
        row = contract_record(symbol, "AsyncFunctionDef", ast.parse("async def f(): pass").body[0], probes[symbol])
        self.assertIn("rollover", row["behavior_samples"][-1]["scope_and_gap"])
        self.assertEqual(probes["gsuid_core.utils.database.global_val_models.CoreDataAnalysis.get_daily_command_totals"],
                         [traffic])

    def test_database_samples_do_not_imply_an_unrestricted_engine(self):
        index = current_probes()
        base = "gsuid_core.utils.database."
        for key in ("bind.DatabaseBind.write_session", "bind.register_plugin_database"):
            self.assertEqual(index[base + key], ["scripts/database_bind_contract.py", "scripts/database_engine_contract.py"])
        self.assertEqual(index[base + "startup.prepare_registered_plugin_databases"], ["scripts/database_bind_contract.py"])
        self.assertEqual(index[base + "base_models.Bind.switch_uid_by_game"], [
            "scripts/database_bind_contract.py", "scripts/orm_contract.py", "scripts/orm_plugin_contract.py",
        ])
        symbol = base + "bind.DatabaseBind.override_for_test"
        self.assertEqual(index[symbol], ["scripts/database_engine_contract.py"])
        row = contract_record(symbol, "FunctionDef", ast.parse("def override_for_test(): pass").body[0], index[symbol])
        self.assertIn("scoped in-memory", row["scope_and_gap"])
        self.assertEqual(index[base + "base_models.User.mark_invalid"], ["scripts/stored_user_contract.py"])

    def test_current_probes_keep_model_ownership_and_distinct_routing_constraints(self):
        index = current_probes()
        model = "gsuid_core.utils.database."
        self.assertIn("scripts/orm_contract.py", index[model + "_legacy_mihoyo_models.GsUID.uid_exist"])
        self.assertNotIn(model + "models.GsUID.uid_exist", index)
        self.assertIn("scripts/binding_snapshot_contract.py", index[model + "base_models.Bind.get_uid_by_game"])
        self.assertIn("scripts/public_api_contract.py", index["gsuid_core.utils.api.ambr.request.get_ambr_icon"])
        symbol = "gsuid_core.sv.Plugins.set"
        node = ast.parse("def set(): pass").body[0]
        row = contract_record(symbol, "FunctionDef", node, index[symbol])
        annotate_current(row)
        samples = {e["probe"]: e["scope_and_gap"] for e in row["behavior_samples"]}
        self.assertIn("scripts/service_contract.py", samples)
        self.assertIn("revocation", samples["scripts/sv_routing_contract.py"])

    def test_request_alias_identity_does_not_imply_endpoint_execution(self):
        symbol = "gsuid_core.utils.api.mys.request.probe_alias"
        self.assertNotIn(symbol, current_probes())
        index = current_probes(request_imports={"request": {"probe_alias": ["api", "PROBE"]}})
        self.assertEqual(index[symbol], ["scripts/mys_request_types_contract.py"])
        self.assertNotIn("gsuid_core.utils.api.mys.api.PROBE", index)
        node = ast.parse("from .api import PROBE as probe_alias").body[0]
        row = contract_record(symbol, "import", node, index[symbol])
        annotate_current(row)
        self.assertIn("identity", row["scope_and_gap"])
        self.assertIn("does not authorize", row["scope_and_gap"])

    def test_current_account_probe_distinguishes_internal_validation_from_export(self):
        index = current_probes()
        for name, status in (("_deal_ck", "internal_only"), ("deal_ck", "sampled")):
            symbol = "gsuid_core.utils.cookie_manager.add_ck." + name
            node = ast.parse(f"async def {name}(): pass").body[0]
            row = contract_record(symbol, "AsyncFunctionDef", node, index[symbol])
            annotate_current(row)
            self.assertEqual(row["loader_status"], status)
            self.assertIn("0.13.0", row["scope_and_gap"])
        self.assertNotIn("gsuid_core.utils.api.mys.account_request.AccountMysApi.check_qrcode", index)

    def test_inherited_binding_operations_link_to_the_defining_classes(self):
        index = probes_by_symbol()
        base = "gsuid_core.utils.database.base_models."
        for method in ("Bind.get_uid_by_game", "BaseModel.select_data", "BaseBotIDModel.update_data_by_uid_without_bot_id"):
            self.assertIn("scripts/binding_contract.py", index[base + method])
        self.assertIn("scripts/orm_contract.py", index[base + "BaseBotIDModel.update_data_by_uid_without_bot_id"])
        self.assertFalse(any(name.startswith("gsuid_core.utils.database.models.GsBind.") for name in index))

    def test_reject_behavior_evidence_with_no_matching_implementation(self):
        probes = {"Base.read": ["sample.py"]}
        check_probe_targets(probes, {"Base.read"})
        with self.assertRaisesRegex(ValueError, "Base.read"):
            check_probe_targets(probes, {"Child.read"})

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

    def test_owner_refresh_evidence_distinguishes_both_issuers_and_local_checks(self):
        index = probes_by_symbol()
        for name in (
            "utils.cookie_manager.add_ck.get_ck_by_stoken",
            "utils.cookie_manager.add_ck.refresh_ck_by_uid_list",
            "buildin_plugins.core_command.user_login.send_refresh_ck_msg",
        ):
            paths = index["gsuid_core." + name]
            self.assertIn("scripts/account_refresh_contract.py", paths)
            self.assertIn("scripts/mys_multi_exchange_contract.py", paths)
            self.assertIn("scripts/mys_domestic_enrollment_contract.py", paths)
        for region_method, comparison in (
            ("get_cookie_token_by_stoken_cn", "mys_domestic_enrollment_contract"),
            ("get_all_token_by_stoken_os", "mys_multi_exchange_contract"),
        ):
            paths = index["gsuid_core.utils.api.mys.account_request.AccountMysApi." + region_method]
            self.assertIn("scripts/mys_exchange_arguments_contract.py", paths)
            self.assertIn(f"scripts/{comparison}.py", paths)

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
        for probe in {path for paths in probes_by_symbol().values() for path in paths}:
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
