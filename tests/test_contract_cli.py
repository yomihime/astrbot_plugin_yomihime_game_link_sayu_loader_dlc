"""The suite menu, subprocess routing and invariants shared by contract cases."""

import ast
from contextlib import redirect_stderr
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "tests/contracts"
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts import cli, paired
from contracts.support.worker_cases import assert_equal


class ContractCliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Inspect public callbacks once, including files with both a local and a
        # paired scenario. Importing a suite would pollute optional-SDK checks.
        cls.scripts, cls.scenarios, cls.comparisons = set(), [], []
        for path in ENTRY.rglob("*.py"):
            module = ".".join(path.relative_to(ENTRY.parent).with_suffix("").parts)
            for node in ast.parse(path.read_text(encoding="utf8")).body:
                if isinstance(node, ast.If) and ast.unparse(node.test) == "__name__ == '__main__'":
                    cls.scripts.add(path.relative_to(ENTRY).as_posix())
                if isinstance(node, ast.FunctionDef) and node.name.startswith("run_"):
                    if node.name == "run_case" or [a.arg for a in node.args.args] == ["parser"]:
                        cls.scenarios.append((module, node.name))
                if isinstance(node, ast.AsyncFunctionDef) and node.name.startswith("exercise"):
                    args = [a.arg for a in node.args.args]
                    if len(args) == 2 and args[0] == "side":
                        cls.comparisons.append((module, node.name))

    def test_every_scenario_has_one_route(self):
        self.assertEqual(self.scripts, {"__main__.py", "paired.py", "integration/check_local.py"})
        self.assertCountEqual(cli.SCENARIOS.values(), self.scenarios)
        self.assertCountEqual(cli.PAIRS.values(), paired.CASES)
        self.assertFalse(cli.SCENARIOS.keys() & cli.PAIRS.keys())
        for (group, _), name in cli.PAIRS.items():
            self.assertEqual(paired.CASES[name], group)

    def test_all_paired_cases_are_reachable_without_importing_their_sdks(self):
        self.assertEqual(paired.CASES.keys(), paired.TARGETS.keys())
        self.assertCountEqual(paired.TARGETS.values(), self.comparisons)
        worker_sets = paired.LOCAL_TOOLS, paired.SDK_PLUGIN, paired.OFFLINE_SAMPLE
        self.assertLessEqual(paired.FULL_DEPENDENCIES.union(*worker_sets), paired.CASES.keys())
        self.assertEqual(sum(map(len, worker_sets)), len(set.union(*worker_sets)))

    def test_menu_and_group_filter_work_without_site_packages(self):
        def menu(*args):
            output = subprocess.check_output(
                [sys.executable, "-ISB", str(ENTRY), "list", *args],
                cwd=ENTRY.parent, encoding="utf8", timeout=15,
            )
            return [line.split("\t") for line in output.splitlines()]

        rows = []
        for group, count in menu():
            selected = menu(group)
            self.assertTrue(all(row[0] == group for row in selected))
            self.assertEqual(len(selected), int(count))
            rows.extend(selected)
        routes = {tuple(row[:2]) for row in rows}
        self.assertEqual(len(rows), len(routes))
        self.assertEqual(routes, (cli.SCENARIOS.keys() | cli.PAIRS.keys()) - {cli.IPC})
        for group, case, *details in rows:
            if name := cli.PAIRS.get((group, case)):
                self.assertEqual(tuple(details), paired.requirements(name))

    def test_child_selection_and_argv_are_scoped_to_one_run(self):
        class Stop(Exception):
            pass

        saved = sys.argv

        for name, callback in (("device", "run_case"), ("device_binding", "run_device_binding")):
            def exercise(parser, case=name):
                self.assertEqual(sys.argv[1:], ["--mode", "native"])
                self.assertEqual(cli.current_command(), ("-IB", "-X", "utf8", str(ENTRY), "mys", case))
                sys.argv.pop()
                raise Stop

            with self.subTest(name=name), patch("contracts.cli.import_module") as load:
                setattr(load.return_value, callback, exercise)
                with self.assertRaises(Stop):
                    cli.run("mys", name, ["--mode", "native"])
                load.assert_called_once_with("contracts.mys.mys_device_contract")
                self.assertIs(sys.argv, saved)
                with self.assertRaises(LookupError):
                    cli.current_command()

    def test_child_requires_success_and_forwards_its_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            output = work / "case.json"
            output.write_text("invalid stale report", encoding="utf8")
            argv = cli.case_command("storage", "orm")
            env = {"HOME": str(work)}
            command = [sys.executable, *argv, "--child", "loader", "--output", output]
            with (
                patch.object(cli, "current_command", return_value=argv),
                patch.object(subprocess, "run") as start,
            ):
                start.side_effect = subprocess.CalledProcessError(1, command)
                with self.assertRaises(subprocess.CalledProcessError):
                    cli.observe_child(
                        sys.executable, "--child", "loader", output=output, cwd=work, timeout=90, env=env,
                    )
                start.assert_called_once_with(command, cwd=work, env=env, timeout=90, check=True)

    def test_unregistered_names_cannot_select_a_module(self):
        for group, name in (("ai", "../cli"), ("mys", "os.path"), ("other", "binding")):
            with self.subTest(group=group, name=name), self.assertRaises(KeyError):
                cli.run(group, name, [])

    def test_both_sides_require_the_supplied_worker_digest_before_execution(self):
        with tempfile.TemporaryDirectory() as folder:
            worker = Path(folder) / "worker.pyz"
            output = Path(folder) / "unexpected.json"
            worker.write_bytes(b"changed")
            options = ["--worker", str(worker), "--worker-sha256", sha256(b"original").hexdigest(),
                       "--output", str(output)]
            for group, case in (
                ("mys", "api_surface"), ("accounts", "binding_snapshot"),
                ("ai", "binding"), ("ai", "favorability"), ("runtime", "scheduler_api"),
            ):
                for side in ("native", "loader"):
                    with self.subTest(case=case, side=side), redirect_stderr(StringIO()) as error:
                        flag = "--child" if case == "binding_snapshot" else "--side"
                        with self.assertRaises(SystemExit) as result:
                            cli.run(group, case, [*options, flag, side])
                        self.assertEqual(result.exception.code, 2)
                        self.assertIn("mismatch", error.getvalue())
                        self.assertFalse(output.exists())

    def test_native_receipts_are_bound_to_the_selected_reference_and_plugin(self):
        from contracts.support.native_contract import REFERENCE_COMMIT
        from contracts.support.reference import COMMIT, LEGACY_BLOBS, MANIFEST_BLOBS, verified_receipt

        lock = json.loads((ROOT / "profiles/lock.json").read_bytes())["genshin"]
        references = ((False, REFERENCE_COMMIT, LEGACY_BLOBS), (True, COMMIT, MANIFEST_BLOBS))
        for current, reference, count in references:
            receipt = dict(reference=reference, verified_blobs=count, manifest_blobs=count,
                           commit=lock["commit"], snapshot=lock["snapshot_sha256"])
            raw = json.dumps(receipt).encode()
            with self.subTest(current=current):
                self.assertEqual(verified_receipt(raw, "genshin", current=current), receipt)
                with self.assertRaises(ValueError):
                    verified_receipt(raw, "genshin", current=not current)
            for field in receipt:
                with self.subTest(current=current, field=field), self.assertRaises(ValueError):
                    changed = {**receipt, field: 0 if field.endswith("_blobs") else "changed"}
                    verified_receipt(json.dumps(changed).encode(), "genshin", current=current)

    def test_shared_comparison_checks_nested_and_extra_fields(self):
        left = {"archives": {"field": ["fixture-content"]}}
        assert_equal(left, {"archives": {"field": ["fixture-content"]}})
        for right in ({}, {"archives": {}}, {"archives": {"field": []}}, dict(left, extra=None)):
            for a, b in ((left, right), (right, left)):
                with self.subTest(right=right), self.assertRaises(AssertionError) as failure:
                    assert_equal(a, b)
                self.assertNotIn("fixture-content", str(failure.exception))

    def test_contract_entry_points_can_relaunch_in_isolated_mode(self):
        other = self.enterContext(tempfile.TemporaryDirectory())
        contracts = ENTRY
        for command in (
            (contracts / "paired.py",),
            (contracts / "integration/check_local.py",),
            (contracts,),
            (contracts, "ai", "command"),
            (contracts, "runtime", "shutdown_event"),
            (contracts, "services", "traffic"),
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
        other = Path(self.enterContext(tempfile.TemporaryDirectory()))
        command = [sys.executable, "-IB", ENTRY / "paired.py"]
        result = subprocess.run(
            [*command, "list"], cwd=other, capture_output=True, timeout=30, check=True
        )
        listed = {line.split("\t")[0] for line in result.stdout.decode().splitlines()[1:]}
        self.assertEqual(listed, set(paired.CASES))
        self.assertLessEqual({"sdk_ai", "scheduler_api", "ai_favorability", "ai_wire"}, listed)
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
