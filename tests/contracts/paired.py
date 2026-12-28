"""Run a named differential against native and packaged code in fresh processes."""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from hashlib import sha256
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

if not __package__:
    _root = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

# Only import the selected case. Some cases inspect which optional SDKs are loaded.
_STANDALONE = {
    "ai": (
        "ai_bridge ai_channel ai_content ai_conversation ai_credential ai_curation ai_federation "
        "ai_ingestion ai_media ai_memory_writes ai_multimodal ai_output ai_proactive "
        "ai_thread_handles ai_trigger sdk_ai"
    ),
    "config": "private_settings sdk_config",
    "integration": "sdk_proxy",
    "messaging": "sdk_triggers",
    "plugins": "sdk_plugin",
    "runtime": "runtime_views worker_ports",
    "services": "resource_manager",
    "storage": "db_ports",
}
_SHARED = (
    ("ai", "ai.ai_binding_contract", "ai_binding ai_favorability"),
    ("ai", "ai.ai_bulk_contract", "ai_bulk ai_migrations"),
    ("ai", "ai.ai_cognition_contract", "ai_cognition ai_nodes"),
    ("ai", "ai.ai_fts_contract", "ai_fts ai_lexical"),
    ("ai", "ai.ai_http_contract", "ai_http ai_http_runs"),
    ("ai", "ai.ai_meme_store_contract", "ai_library ai_meme_store"),
    ("ai", "ai.ai_persona_contract", "ai_kit ai_persona"),
    ("ai", "ai.ai_provider_contract", "ai_provider ai_wire"),
    ("ai", "ai.ai_task_state_contract", "ai_task_state ai_turns"),
    ("ai", "ai.ai_web_contract", "ai_search ai_web"),
    ("messaging", "storage.user_directory_contract", "inbound_profile"),
    ("plugins", "runtime.lifecycle_registration_contract", "registry_retirement"),
    ("runtime", "runtime.webconsole_contract", "scheduler_api task_models"),
    ("services", "plugins.import_layout_contract", "service_discovery"),
    ("storage", "storage.sqlite_writes_contract", "database_group orm_retry"),
)


def _catalog():
    groups = {}
    targets = {}
    for group, names in _STANDALONE.items():
        for name in names.split():
            groups[name] = group
            targets[name] = f"contracts.{group}.{name}_contract", "exercise"
    for group, module, names in _SHARED:
        for name in names.split():
            if name in groups:
                raise ValueError(f"duplicate comparison {name}")
            groups[name] = group
            targets[name] = f"contracts.{module}", "exercise_" + name.removeprefix("ai_")
    return groups, targets


CASES, TARGETS = _catalog()
SDK_PLUGIN = {"private_settings", "scheduler_api"}
OFFLINE_SAMPLE = {"ai_favorability"}
LOCAL_TOOLS = {
    "ai_channel",
    "ai_federation",
    "ai_http_runs",
    "ai_kit",
    "ai_provider",
    "ai_trigger",
    "ai_turns",
    "sdk_ai",
    "task_models",
}
FULL_DEPENDENCIES = {"ai_channel", "ai_provider", "ai_trigger"}


def requirements(name):
    worker = "sample"
    if name in SDK_PLUGIN:
        worker = "SdkProbe"
    elif name in LOCAL_TOOLS:
        worker = "LocalTools (+local AI tools)"
    elif name in OFFLINE_SAMPLE:
        worker = "sample (offline)"
    return worker, "full" if name in FULL_DEPENDENCIES else "worker"


def list_cases():
    """Describe fixture requirements without importing any case or game plugin."""
    print("case\tworker\tloader dependencies")
    for name in sorted(CASES):
        print(name, *requirements(name), sep="\t")


def isolated_env(work):
    env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "PATH"}}
    env.update(TEMP=str(work), TMP=str(work), TMPDIR=str(work), HOME=str(work), USERPROFILE=str(work))
    return env


def add_arguments(run):
    run.add_argument("--worker", type=Path, required=True)
    run.add_argument("--worker-sha256", required=True)
    run.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--side", choices=("native", "loader_sdk", "loader"), help=argparse.SUPPRESS)


def main():
    if not __debug__:
        raise RuntimeError("Contracts require enabled assertions")
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="List cases and the worker fixtures they need.")
    run = commands.add_parser("run", help="Compare one case in isolated processes.")
    run.add_argument("case", choices=sorted(CASES))
    add_arguments(run)
    args = parser.parse_args()
    if args.command == "list":
        list_cases()
        return
    run_pair(parser, args)


def run_pair(parser, args):
    from contracts.support.reference import COMMIT, REFERENCE, copy_reference

    worker = args.worker.resolve()
    if sha256(worker.read_bytes()).hexdigest() != args.worker_sha256:
        parser.error("worker fingerprint mismatch")
    location, callback = TARGETS[args.case]
    case = import_module(location)
    if hasattr(case, "OPTIONAL_BY_CASE"):
        optional = case.OPTIONAL_BY_CASE.get(args.case)
    else:
        optional = getattr(case, "OPTIONAL_DEPENDENCIES", None)
    sides = ("native", "loader_sdk", "loader") if optional else ("native", "loader")
    if args.side and args.side not in sides:
        parser.error("this case has no separate SDK comparison")
    if args.side:
        if args.side == "loader" and optional:
            missing = [key for key, (name, _) in optional.items() if find_spec(name) is None]
            args.output.with_suffix(".missing").write_text(json.dumps(missing), encoding="utf8")
        report = asyncio.run(getattr(case, callback)(args.side, worker))
    else:
        report = {"reference": COMMIT, "worker_sha256": args.worker_sha256}
        timestamp = str(time.time())
        with TemporaryDirectory(prefix="sayu-pair-") as tmp:
            for side in sides:
                work = Path(tmp) / side
                work.mkdir()
                if side == "native":
                    report.update(copy_reference(REFERENCE, work))
                exe = args.loader_python.resolve() if side == "loader" else sys.executable
                output = work / "observed.json"
                env = dict(isolated_env(work), SAYU_FIXTURE_TIMESTAMP=timestamp)
                subprocess.run(
                    [
                        exe,
                        "-IB",
                        "-X",
                        "utf8",
                        str(Path(__file__).resolve()),
                        "run",
                        args.case,
                        "--worker",
                        worker,
                        "--worker-sha256",
                        args.worker_sha256,
                        "--output",
                        output,
                        "--side",
                        side,
                    ],
                    cwd=work,
                    check=True,
                    env=env,
                    timeout=120,
                )
                report[side] = json.loads(output.read_bytes())
                if side == "loader" and optional:
                    report["missing_dependencies"] = json.loads(output.with_suffix(".missing").read_bytes())
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
    if args.side:
        return
    for side in sides[1:]:
        expected, actual = report["native"].copy(), report[side]
        if side == "loader" and optional:
            for name in report["missing_dependencies"]:
                expected[name] = optional[name][1]
        assert expected == actual, (
            side,
            [
                k
                for k in sorted(expected.keys() | actual.keys())
                if k not in actual or k not in expected or expected[k] != actual[k]
            ],
        )


if __name__ == "__main__":
    main()
