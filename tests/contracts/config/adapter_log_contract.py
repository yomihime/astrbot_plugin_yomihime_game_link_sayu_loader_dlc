"""Compare the pinned GsLogger and worker adapter protocol without a network peer."""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

async def observe(Bot, Event, GsLogger, connected, disconnect_error):
    import msgspec

    class Socket:
        def __init__(self):
            self.application_state = connected
            self.payloads = []
            self.error = None
            self.close_during_send = False
            self.attempts = 0

        async def send_bytes(self, payload):
            self.attempts += 1
            if self.close_during_send:
                self.application_state = None
            if self.error is not None:
                raise self.error
            self.payloads.append(payload)

    old_socket = Socket()
    new_socket = Socket()
    adapter = SimpleNamespace(logger=GsLogger("peer", old_socket))
    bot = Bot(adapter, Event(bot_id="event-platform"))
    assert bot.logger is adapter.logger
    for level, value in (
        ("info", "log text"),
        ("warning", 3),
        ("error", {"detail": [1, None]}),
        ("success", b"sample"),
    ):
        message = bot.logger.get_msg_send(level.upper(), value)
        assert message.bot_id == "peer" and message.content[0].data == value
        assert message.target_type is None and message.target_id is None
        assert await getattr(bot.logger, level)(value) is None
        assert old_socket.payloads[-1] == msgspec.json.encode(message)
    previous = bot.logger
    adapter.logger = GsLogger("peer", new_socket)
    assert bot.logger is adapter.logger and bot.logger is not previous
    await bot.logger.success("reconnected")
    assert (len(old_socket.payloads), len(new_socket.payloads)) == (4, 1)
    failures = {}
    for case, before, during, exc in (
        ("closed_before_send", True, False, None),
        ("disconnect", False, False, disconnect_error),
        ("closed_during_send", False, True, RuntimeError("connection closed")),
        ("asgi_close", False, False, RuntimeError("Unexpected ASGI message")),
        ("connected_runtime_error", False, False, RuntimeError("adapter failure")),
        ("other_io_error", False, False, OSError("adapter failure")),
    ):
        peer = Socket()
        peer.error, peer.close_during_send = exc, during
        if before:
            peer.application_state = None
        logger = GsLogger("peer", peer)
        try:
            await logger.info(None)
        except (RuntimeError, OSError) as error:
            kind = type(error).__name__
        else:
            kind = None
        failures[case] = [kind, peer.attempts, logger.bot is None]
        if logger.bot is None:
            await logger.info("disconnected")
            assert peer.attempts == 1
    offline_logger = GsLogger("peer", None)
    assert await offline_logger.warning(None) is None
    for logger in (bot.logger, offline_logger):
        try:
            await logger.error(object())
        except TypeError:
            pass
        else:
            raise AssertionError("expected msgspec encoding error before send")
    assert new_socket.attempts == 1
    return {
        "wire_sha256": [
            hashlib.sha256(p).hexdigest()
            for p in old_socket.payloads + new_socket.payloads
        ],
        "errors": failures,
    }


def main():
    from contracts.support.reference import COMMIT as REFERENCE_COMMIT, REFERENCE, copy_reference
    from contracts.support.native_contract import ROOT, offline

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reference", type=Path, default=REFERENCE
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--worker", type=Path, default=ROOT / "worker")
    parser.add_argument("--worker-sha256")
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--side", choices=("loader", "native"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    worker = args.worker.resolve()
    if worker.is_file():
        if hashlib.sha256(worker.read_bytes()).hexdigest() != args.worker_sha256:
            parser.error("packaged --worker requires its exact --worker-sha256")
    elif args.worker_sha256 or not worker.is_dir():
        parser.error("invalid source or packaged worker")
    if args.side:
        # Windows Proactor creates its private wakeup socket during loop setup.
        loop = asyncio.new_event_loop()
        sys.addaudithook(offline)
        if args.side == "loader":
            sys.path.insert(0, str(worker))
            import sayu_compat
            from plugin_adapter_log import WebSocketDisconnect, WebSocketState

            sayu_compat.install("Example", "ex", Path.cwd() / "data")
        else:
            sys.path.insert(0, str(Path.cwd()))
            from starlette.websockets import WebSocketDisconnect, WebSocketState
        from gsuid_core.bot import Bot, GsLogger as BotLogger
        from gsuid_core.gs_logger import GsLogger
        from gsuid_core.models import Event

        assert BotLogger is GsLogger
        try:
            result = loop.run_until_complete(
                observe(
                    Bot,
                    Event,
                    GsLogger,
                    WebSocketState.CONNECTED,
                    WebSocketDisconnect(1006),
                )
            )
        finally:
            loop.close()
    else:
        result = {"reference": REFERENCE_COMMIT, "worker_sha256": args.worker_sha256}
        with tempfile.TemporaryDirectory(prefix="sayu-adapter-log-") as tmp:
            for side in ("native", "loader"):
                work = Path(tmp) / side
                work.mkdir()
                if side == "native":
                    copy_reference(args.reference.resolve(), work)
                output = work / "result.json"
                cmd = [
                    sys.executable
                    if side == "native"
                    else str(args.loader_python.resolve()),
                    "-IB",
                    "-X",
                    "utf8",
                    __file__,
                    "--side",
                    side,
                    "--worker",
                    str(worker),
                    "--output",
                    str(output),
                ]
                if args.worker_sha256:
                    cmd.extend(["--worker-sha256", args.worker_sha256])
                subprocess.run(cmd, cwd=work, check=True, timeout=120)
                result[side] = json.loads(output.read_bytes())
        if result["native"] != result["loader"]:
            raise AssertionError(result)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
