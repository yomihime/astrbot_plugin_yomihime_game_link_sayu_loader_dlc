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
CASES = {
    "ai_binding": "ai",
    "ai_bridge": "ai",
    "ai_bulk": "ai",
    "ai_channel": "ai",
    "ai_cognition": "ai",
    "ai_content": "ai",
    "ai_conversation": "ai",
    "ai_credential": "ai",
    "ai_curation": "ai",
    "ai_favorability": "ai",
    "ai_federation": "ai",
    "ai_fts": "ai",
    "ai_http": "ai",
    "ai_http_runs": "ai",
    "ai_ingestion": "ai",
    "ai_kit": "ai",
    "ai_lexical": "ai",
    "ai_library": "ai",
    "ai_media": "ai",
    "ai_meme_store": "ai",
    "ai_memory_writes": "ai",
    "ai_migrations": "ai",
    "ai_multimodal": "ai",
    "ai_nodes": "ai",
    "ai_output": "ai",
    "ai_persona": "ai",
    "ai_proactive": "ai",
    "ai_provider": "ai",
    "ai_search": "ai",
    "ai_task_state": "ai",
    "ai_thread_handles": "ai",
    "ai_trigger": "ai",
    "ai_turns": "ai",
    "ai_web": "ai",
    "ai_wire": "ai",
    "database_group": "storage",
    "db_ports": "storage",
    "inbound_profile": "messaging",
    "orm_retry": "storage",
    "private_settings": "config",
    "registry_retirement": "plugins",
    "resource_manager": "services",
    "runtime_views": "runtime",
    "scheduler_api": "runtime",
    "sdk_ai": "ai",
    "sdk_config": "config",
    "sdk_plugin": "plugins",
    "sdk_proxy": "integration",
    "sdk_triggers": "messaging",
    "service_discovery": "services",
    "task_models": "runtime",
    "worker_ports": "runtime",
}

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
    case = import_module(f"contracts.{CASES[args.case]}.{args.case}_contract")
    optional = getattr(case, "OPTIONAL_DEPENDENCIES", None)
    sides = ("native", "loader_sdk", "loader") if optional else ("native", "loader")
    if args.side and args.side not in sides:
        parser.error("this case has no separate SDK comparison")
    if args.side:
        if args.side == "loader" and optional:
            missing = [key for key, (name, _) in optional.items() if find_spec(name) is None]
            args.output.with_suffix(".missing").write_text(json.dumps(missing), encoding="utf8")
        report = asyncio.run(case.exercise(args.side, worker))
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
