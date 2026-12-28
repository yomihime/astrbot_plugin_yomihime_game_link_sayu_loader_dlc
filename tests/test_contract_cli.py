"""The suite menu, subprocess routing and invariants shared by contract cases."""

import ast
from contextlib import redirect_stderr
from hashlib import sha256
from io import StringIO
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
    def test_every_scenario_has_one_route(self):
        defined = set()
        scripts = set()
        for path in ENTRY.rglob("*.py"):
            body = ast.parse(path.read_text(encoding="utf8")).body
            if any(
                isinstance(node, ast.If) and ast.unparse(node.test) == "__name__ == '__main__'"
                for node in body
            ):
                scripts.add(path.relative_to(ENTRY).as_posix())
            if any(isinstance(node, ast.FunctionDef) and node.name == "run_case" for node in body):
                defined.add(f"contracts.{path.parent.name}.{path.stem}")
        self.assertEqual(scripts, {"__main__.py", "paired.py", "integration/check_local.py"})
        self.assertCountEqual(cli.SCENARIOS.values(), defined)
        self.assertCountEqual(cli.PAIRS.values(), paired.CASES)
        self.assertFalse(cli.SCENARIOS.keys() & cli.PAIRS.keys())
        for (group, _), name in cli.PAIRS.items():
            self.assertEqual(paired.CASES[name], group)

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

        def exercise(parser):
            self.assertEqual(sys.argv[1:], ["--mode", "native"])
            self.assertEqual(cli.current_command(), ("-IB", "-X", "utf8", str(ENTRY), "mys", "device"))
            sys.argv.pop()
            raise Stop

        with patch("contracts.cli.import_module") as load:
            load.return_value.run_case = exercise
            with self.assertRaises(Stop):
                cli.run("mys", "device", ["--mode", "native"])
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
            for group, case in (("mys", "api_surface"), ("accounts", "binding_snapshot"), ("ai", "binding")):
                for side in ("native", "loader"):
                    with self.subTest(case=case, side=side), redirect_stderr(StringIO()) as error:
                        flag = "--child" if case == "binding_snapshot" else "--side"
                        with self.assertRaises(SystemExit) as result:
                            cli.run(group, case, [*options, flag, side])
                        self.assertEqual(result.exception.code, 2)
                        self.assertIn("mismatch", error.getvalue())
                        self.assertFalse(output.exists())

    def test_shared_comparison_checks_nested_and_extra_fields(self):
        left = {"archives": {"field": ["fixture-content"]}}
        assert_equal(left, {"archives": {"field": ["fixture-content"]}})
        for right in ({}, {"archives": {}}, {"archives": {"field": []}}, dict(left, extra=None)):
            for a, b in ((left, right), (right, left)):
                with self.subTest(right=right), self.assertRaises(AssertionError) as failure:
                    assert_equal(a, b)
                self.assertNotIn("fixture-content", str(failure.exception))
