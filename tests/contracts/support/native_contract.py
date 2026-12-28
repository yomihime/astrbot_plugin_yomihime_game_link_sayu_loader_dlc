"""Exercise a pinned gsuid_core checkout with an in-memory adapter.

Run with the upstream uv.lock environment. The harness copies gsuid_core into
a fresh working directory because the native data root is relative to its code.
"""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.support.contract_inputs import PHASES, event_for  # noqa: E402

FIXTURE = ROOT / "tests" / "contract_fixture" / "contract_probe"

REFERENCE_COMMIT = "96cd7353be3100ff982bccc33e554961837c778e"
MANIFEST_SHA256 = "f53bee7020c134de04f6cac0318df78d5a53e8a8e5248c4fe6c2bb12c3ca6c37"


def copy_reference(
    reference, work, *, commit=REFERENCE_COMMIT, manifest_digest=MANIFEST_SHA256, with_sdk=False,
):
    # Support a git checkout or the GitHub trees API response for a source archive.
    sdk_root = "packages/gscore-sdk/"
    directories = ["gsuid_core/"]
    files = ["uv.lock"]
    if with_sdk:
        directories.append(sdk_root + "gscore_sdk/")
        files.extend((sdk_root + "LICENSE", sdk_root + "pyproject.toml"))
    tree_file = reference.parent / "reference-tree.json"
    if tree_file.exists():
        rows = json.loads(tree_file.read_text("utf-8-sig"))["tree"]
        manifest = {r["path"]: r["sha"] for r in rows if r["type"] == "blob"}
    else:
        tree = subprocess.check_output(
            [
                "git",
                "-C",
                str(reference),
                "ls-tree",
                "-rz",
                commit,
                "--",
                *directories,
                *files,
            ]
        )
        manifest = {}
        for row in tree.decode("utf8").split("\0"):
            if row:
                meta, name = row.split("\t", 1)
                manifest[name] = meta.split()[2]
    manifest = {
        p: h
        for p, h in manifest.items()
        if p.startswith(tuple(directories)) or p in files
    }
    if (
        hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
        != manifest_digest
    ):
        raise ValueError("reference manifest does not match the pinned upstream tree")
    copied = 0
    for name, expected in manifest.items():
        path = reference / name
        if not path.is_file():
            raise ValueError(f"missing pinned reference blob: {name}")
        data = path.read_bytes()
        header = f"blob {len(data)}\0".encode()
        if hashlib.sha1(header + data).hexdigest() != expected:
            raise ValueError(f"reference blob mismatch: {name}")
        # The reference normally imports this workspace member as an editable
        # distribution. Place its verified modules beside the isolated Core.
        target = work / (name.removeprefix(sdk_root) if name.startswith(sdk_root + "gscore_sdk/") else name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        copied += 1
    return {"verified_blobs": copied, "manifest_blobs": len(manifest)}


def normalized(receipt):
    phases = []
    for phase in receipt["phases"]:
        phases.append(
            {
                "commands": [
                    {"input": c["input"], "messages": c["messages"], "status": c["status"]}
                    for c in phase["commands"]
                ],
                "trace": phase["trace"],
                "timer_fired": phase["ticks"] > 0,
                "quiet_after_stop": phase["quiet_after_stop"],
            }
        )
    return phases


def validate(receipt, *, has_native_master):
    phases = normalized(receipt)
    if len(phases) != 2:
        raise ValueError("missing worker generation")
    expected = [
        [
            "import",
            "start",
            "start-error",
            "inspect",
            "first",
            "second",
            "state",
            "failure",
            "state",
            "group",
            "direct",
            *(["admin"] if has_native_master else []),
            "shutdown",
        ],
        ["import", "start", "start-error", "state", "shutdown"],
    ]
    for i, phase in enumerate(phases):
        if [c["input"] for c in phase["commands"]] != PHASES[i]:
            raise ValueError(f"input sequence differs in generation {i}")
        if [row["label"] for row in phase["trace"]] != expected[i]:
            raise ValueError(f"trace differs in generation {i}")
        if not phase["timer_fired"] or not phase["quiet_after_stop"]:
            raise ValueError(f"timer lifecycle differs in generation {i}")
    if has_native_master and phases[0]["trace"][-2] != {"label": "admin", "actor": "owner", "pm": 0}:
        raise ValueError("native master grant did not reach the expected actor")
    for phase in phases:
        for command in phase["commands"]:
            expected_status = "success" if command["messages"] else "no_match"
            if command["input"] == "cpfail":
                expected_status = "upstream_error"
            if command["status"] != expected_status:
                raise ValueError(f"incorrect result status for {command['input']}")
    messages = [[c["messages"] for c in phase["commands"]] for phase in phases]
    if messages[0][1:] != [
        ["first", "second"],
        ["count 1/1"],
        [],
        [],
        ["count 2/2"],
        [],
        ["group actor2 room"],
        [],
        ["direct actor2"],
        [],
        ["admin owner 0"] if has_native_master else [],
    ] or messages[1] != [["count 1/3"], []]:
        raise ValueError("reply, blocking or state behavior differs")
    event = next(row.copy() for row in phases[0]["trace"] if row["label"] == "inspect")
    event.pop("label")
    if messages[0][0] != [json.dumps(event, sort_keys=True)]:
        raise ValueError("event fields differ between trace and outgoing response")


def offline(event, args):
    if event in {
        "socket.getaddrinfo",
        "socket.connect",
        "socket.bind",
        "subprocess.Popen",
    }:
        raise PermissionError(f"offline fixture blocked {event}")


async def run_phase(work, phase, *, configure_master=True, single_file=False):
    sys.addaudithook(offline)
    sys.path.insert(0, str(work))
    from gsuid_core.utils.database.base_models import init_database

    await init_database()
    from gsuid_core.config import core_config

    core_config.set_config("masters", ["owner"] if configure_master else [])
    from starlette.websockets import WebSocketState
    from gsuid_core.aps import shutdown_scheduler, start_scheduler
    from gsuid_core.bot import _Bot
    from gsuid_core.handler import decode_inbound_frame, handle_event
    from gsuid_core.utils.database import startup  # noqa: F401  (register migration hooks)
    from gsuid_core.server import (
        GsServer,
        core_start_before_execute,
        core_start_execute,
        core_shutdown_execute,
    )

    class Adapter:
        application_state = WebSocketState.CONNECTED

        def __init__(self):
            self.frames = []

        async def send_bytes(self, data):
            self.frames.append(json.loads(data))

    trace = work / "data" / "contract_probe" / "trace.jsonl"
    reports = work / "data" / "logs" / "error_reports"
    old_reports = set(reports.glob("*.json"))
    previous = len(trace.read_text("utf8").splitlines()) if trace.exists() else 0
    server = GsServer()
    plugin_name = "contract_probe.py" if single_file else "contract_probe"
    modules = server.load_plugin(work / "gsuid_core" / "plugins" / plugin_name)
    if not isinstance(modules, list) or len(modules) != 1:
        raise RuntimeError(f"fixture discovery failed: {modules!r}")
    for module in modules:
        server.cached_import(*module)

    await core_start_before_execute()
    await core_start_execute()
    await start_scheduler()
    adapter = Adapter()
    bot = _Bot("contract", adapter)
    bot.start_send_worker()
    process = asyncio.create_task(bot._process())
    commands = []
    try:
        inputs = PHASES[phase]
        for number, text in enumerate(inputs, start=1):
            event = event_for(phase, number)
            frame = {
                "bot_id": event["adapter_id"],
                "bot_self_id": "fixture",
                "msg_id": event["message_id"],
                "user_type": event["conversation_kind"],
                "group_id": event["group_id"] or None,
                "user_id": event["actor_id"],
                "user_pm": 6,
                "content": [{"type": "text", "data": text}],
            }
            msg = decode_inbound_frame(json.dumps(frame).encode(), "contract")
            if msg is None:
                raise RuntimeError("native frame decoder rejected fixture")
            before = len(trace.read_text("utf8").splitlines())
            reported = set(reports.glob("*.json"))
            await handle_event(bot, msg)
            await asyncio.wait_for(bot.queue.join(), 10)
            await asyncio.wait_for(bot._send_queue.join(), 10)
            parts = []
            for sent in adapter.frames:
                target_id = event["group_id"] or event["actor_id"]
                if (
                    sent["target_type"] != event["conversation_kind"]
                    or sent["target_id"] != target_id
                ):
                    raise ValueError(f"incorrect native destination: {sent!r}")
                content = sent["content"]
                if event["group_id"]:
                    if content[-1] != {"type": "group", "data": target_id}:
                        raise ValueError("native group routing segment missing")
                    content = content[:-1]
                parts.extend(content)
            if any(part["type"] != "text" for part in parts):
                raise ValueError(f"unexpected native outgoing content: {parts!r}")
            messages = [part["data"] for part in parts]
            events = [json.loads(line)["label"] for line in trace.read_text("utf8").splitlines()[before:]]
            if set(reports.glob("*.json")) - reported:
                status = "upstream_error"
            elif messages:
                status = "success"
            else:
                status = "handled_no_output" if any(label != "tick" for label in events) else "no_match"
            commands.append({"input": text, "messages": messages, "status": status})
            adapter.frames.clear()
        await asyncio.sleep(0.55)
    finally:
        process.cancel()
        bot._send_task.cancel()
        await asyncio.gather(process, bot._send_task, return_exceptions=True)
        await shutdown_scheduler()
        await core_shutdown_execute()
    lines = trace.read_text("utf8").splitlines()
    records = [json.loads(line) for line in lines[previous:]]
    controlled_errors = 0
    for path in set(reports.glob("*.json")) - old_reports:
        report = json.loads(path.read_text("utf8"))
        if report.get("event") == "fixture controlled failure":
            controlled_errors += 1
    if controlled_errors != inputs.count("cpfail"):
        raise ValueError("native exception report does not match the failure stimulus")
    await asyncio.sleep(0.55)
    return {
        "commands": commands,
        "trace": [r for r in records if r["label"] != "tick"],
        "ticks": sum(r["label"] == "tick" for r in records),
        "quiet_after_stop": trace.read_text("utf8").splitlines() == lines,
        "controlled_exception_reports": controlled_errors,
    }


def run_reference(args, work):
    from contracts.support import reference as current_reference
    from contracts.support.paired_worker import isolated_env

    sources = current_reference.copy_reference(args.reference, work)
    plugins = work / "gsuid_core/plugins"
    source = plugins / ("contract_probe.py" if args.single_file else "contract_probe/__init__.py")
    source.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURE / "__init__.py", source)
    phases = []
    for i in range(len(PHASES)):
        output = work / f"phase-{i}.json"
        with (work / f"phase-{i}.log").open("wb") as log:
            result = subprocess.run(
                [
                    sys.executable,
                    "-IB",
                    "-X",
                    "utf8",
                    __file__,
                    "--phase",
                    str(i),
                    "--output",
                    str(output),
                    *(["--without-master"] if args.without_master else []),
                    *(["--single-file"] if args.single_file else []),
                ],
                cwd=work,
                env=isolated_env(work),
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=120,
            )
        if result.returncode:
            detail = Path(log.name).read_text("utf8", errors="replace").splitlines()
            raise RuntimeError(f"Phase {i} failed: {detail[-1] if detail else result.returncode}")
        phases.append(json.loads(output.read_text("utf8")))
    return {
        "reference_commit": current_reference.COMMIT,
        "reference_sources": sources,
        "reference_lock_sha256": hashlib.sha256(
            (work / "uv.lock").read_bytes()
        ).hexdigest(),
        "fixture_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "source_layout": "single" if args.single_file else "directory",
        "phases": phases,
    }


def main():
    from contracts.support.reference import REFERENCE

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reference", type=Path, default=REFERENCE
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--single-file", action="store_true", help="Install the fixture as a standalone plugin")
    parser.add_argument(
        "--without-master",
        action="store_true",
        help="run with the same ordinary member permissions as the Loader fixture",
    )
    parser.add_argument(
        "--compare-loader", type=Path, help="compare with a Loader receipt as ordinary members"
    )
    parser.add_argument(
        "--phase", type=int, choices=range(len(PHASES)), help=argparse.SUPPRESS
    )
    args = parser.parse_args()
    if args.compare_loader:
        # The host has no local test master. Match both sides as ordinary users.
        args.without_master = True
    if args.phase is not None:
        receipt = asyncio.run(
            run_phase(Path.cwd(), args.phase, configure_master=not args.without_master, single_file=args.single_file)
        )
    else:
        with tempfile.TemporaryDirectory(prefix="sayu-native-") as tmp:
            receipt = run_reference(args, Path(tmp))
    args.output.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), "utf8")
    if args.phase is None:
        validate(receipt, has_native_master=not args.without_master)
        if args.compare_loader:
            loader = json.loads(args.compare_loader.read_text("utf8"))
            if loader.get("source_layout", "directory") != receipt["source_layout"]:
                raise ValueError("native and loader source layouts differ")
            validate(loader, has_native_master=False)
            if loader.get("fixture_sha256") != receipt["fixture_sha256"]:
                raise ValueError("native and loader fixture hashes differ")
            if normalized(receipt) != normalized(loader):
                raise ValueError("native and loader receipts differ")
            print("All ordinary-member inputs match in both generations.")


if __name__ == "__main__":
    main()
