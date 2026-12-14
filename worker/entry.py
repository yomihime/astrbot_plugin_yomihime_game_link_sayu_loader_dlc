"""Serve requests on a single event loop until this module generation retires."""

import asyncio
from contextlib import nullcontext
import errno
import json
import os
import sys
from pathlib import Path

import sayu_compat
import game_profile
from port_errors import Unsupported
from game_profile import OFFLINE, OWNER_WRITES, PACKAGE, PREFIX, RUNTIME_MODE
from images import display_parts, prepare_owner_parts, prepare_public_parts
from plugin_runtime import PluginRuntime
from plugin_bindings import binding_scope
from plugin_interaction import CommandDialogue
from resource_httpx import stream_scope
from service_settings import management_scope
from target_transport import private_command_reply
from worker_architecture import (
    configure_worker_architecture,
    UnsupportedWindowsArchitecture,
)
from worker_storage import install_write_guard


class Worker:
    def __init__(self, source, data, *, inventory_admins=(), inventory_reader=None):
        self.source = source
        self.data = data
        self.plugin = PluginRuntime(
            self.data, inventory_admins=inventory_admins, inventory_reader=inventory_reader
        )
        self.reads = None

    async def start(self):
        self.downloads = sayu_compat.install(
            PACKAGE, PREFIX, self.data, source_root=self.source
        )
        if RUNTIME_MODE != "package":
            raise ValueError("package initialization is required")
        from resource_broker import CLIENT, startup_resources

        if CLIENT is not None:
            from resource_demand import ResourceReads, install_read_audit

            self.reads = ResourceReads(self.downloads, game_profile, CLIENT)
            self.downloads.mirror.demand = self.reads
            install_read_audit()

        with management_scope(writable=True), startup_resources():
            await self.plugin.start(self.source, PACKAGE)

    async def handle(self, request, *, player_write=None, conversation=None):
        if request.get("op") == "inventory":
            report = {
                "mode": RUNTIME_MODE,
                "adapter_log_counts": sayu_compat.adapter_log_counts(),
                "registered": sayu_compat.registration_counts(),
                "modules": self.plugin.modules,
                "failed_jobs": sorted(self.plugin.failed_jobs),
                "failed_hook_phases": dict(self.plugin.hook_errors),
                "database_migrations": dict(self.plugin.orm.report),
                "downloads": self.downloads.mirror.diagnostics(),
            }
            if request.get("list_triggers"):
                report["triggers"] = sayu_compat.registered_triggers()
            from resource_broker import CLIENT

            if CLIENT is not None:
                report["public_resource_startup"] = CLIENT.startup_diagnostics
                report["public_static_httpx"] = list(getattr(CLIENT, "static_httpx", ()))
            return report
        if request.get("op") is not None:
            raise ValueError("unknown operation")
        event = request["event"]
        owner_action = (
            request.get("owner_action") is True
            and request.get("private_image") is True
            and request.get("capability_id") in OWNER_WRITES
            and event.get("conversation_kind") == "direct"
            and not event.get("group_id")
            and bool(event.get("actor_id") and event.get("adapter_id"))
        )
        from player_http import player_scope

        from player_sources import FORM_CAPABILITY, REMOTE_FORM_PORTS
        remote = owner_action and (game_profile.MODULE_ROUTE, request["capability_id"]) in REMOTE_FORM_PORTS
        account = owner_action and (request["capability_id"] == "account" or remote)
        if remote:
            if not (OFFLINE or getattr(game_profile, "PUBLIC_RESOURCES_ONLY", False)):
                raise Unsupported("protected account requests require an isolated worker")
            from player_form_client import form_client
        # A full adapter conversation and an owner prompt use distinct transports.
        if conversation is not None and (not account or remote):
            raise Unsupported("interactive account delivery requires a private account command")
        nonce = request.get("player_invocation")
        dialogue = request.get("dialogue_invocation")
        if dialogue is not None and (not owner_action or remote or conversation is not None):
            raise Unsupported("interactive prompts require a bound private command")
        with (
            conversation.open(event) if conversation is not None else nullcontext(),
            private_command_reply(event) if owner_action and event.get("message_id") and conversation is None
            else nullcontext(),
            form_client() if remote else nullcontext(),
            management_scope(),
            stream_scope(),
            self.reads.scope() if self.reads is not None else nullcontext(),
            binding_scope(
                event.get("actor_id"),
                event.get("adapter_id"),
                request["private_image"],
                preferences=owner_action,
                uid_read=owner_action,
                uid_write=owner_action,
                account_records=account,
                # This is a grant to store local preferences only. No transport
                # or websocket identity is implied by a private command.
                subscription_event=(event.get("bot_self_id", ""), event.get("message_id", ""))
                if account and not remote else None,
            ),
            player_scope(
                game_profile.MODULE_ROUTE, nonce, player_write, event["actor_id"], event["adapter_id"]
            )
            if account and nonce is not None and player_write is not None else nullcontext() as io_lock,
            CommandDialogue(dialogue, player_write, event, io_lock or asyncio.Lock()).open()
            if dialogue is not None else nullcontext(),
        ):
            parts = await sayu_compat.dispatch(request["text"], **event)
        if parts is sayu_compat.HANDLED_NO_OUTPUT:
            return {"handled_no_output": True}
        parts = display_parts(parts, account=request.get("capability_id") in ("account", FORM_CAPABILITY))
        if request["private_image"]:
            parts = prepare_owner_parts(parts, self.source, PACKAGE)
        else:
            parts = prepare_public_parts(parts, self.source, PACKAGE)
        return {"parts": parts}


def send(output, message):
    data = json.dumps(message, ensure_ascii=True, allow_nan=False).encode("ascii")
    if len(data) > 6 * 1024 * 1024:
        data = b'{"error":"unsupported_message"}'
    output.write(len(data).to_bytes(4, "big") + data)
    output.flush()


def error_code(exc):
    from plugin_account_intake import IssuerUnavailable
    from player_http import MissingPlayerAuthority, PlayerExchangeUnknown

    if isinstance(exc, MissingPlayerAuthority):
        return "player_read_unavailable"
    if isinstance(exc, PlayerExchangeUnknown):
        return "player_exchange_unknown"
    if isinstance(exc, IssuerUnavailable):
        return "account_issuer_unavailable"
    if isinstance(exc, sayu_compat.NoMatch):
        return "no_match"
    if isinstance(exc, sayu_compat.UnsupportedMessage):
        return "unsupported_message"
    if isinstance(exc, (ImportError, NotImplementedError, Unsupported)):
        return "missing_port"
    return "upstream_error"


async def serve(output):
    if OFFLINE or getattr(game_profile, "PUBLIC_RESOURCES_ONLY", False):
        from worker_storage import install_offline_guard

        install_offline_guard()
    worker = Worker(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
    from plugin_restart import supervision_request

    worker.plugin.request_restart = supervision_request(
        worker.source.parent, os.environ.pop("SAYU_GENERATION", None)
    )
    try:
        await worker.start()
    except Exception as exc:
        send(
            output,
            {"error": error_code(exc), "phase": "startup", "type": type(exc).__name__},
        )
        return
    try:
        # An immediate scheduler job can already be awaiting shutdown hooks.
        # Publish readiness only after it has also published the recycle marker.
        async with worker.plugin.delivery_gate:
            send(
                output,
                {
                    "ready": not worker.plugin.shutdown_started,
                    "mode": RUNTIME_MODE,
                    "failed_modules": sum(
                        error is not None for error in worker.plugin.modules.values()
                    ),
                },
            )
        if worker.reads is not None:
            worker.reads.start()
        while True:
            line = await asyncio.to_thread(sys.stdin.buffer.readline, 16385)
            if not line:
                break
            if not line.endswith(b"\n") or len(line) > 16384:
                raise ValueError("invalid request frame")
            try:
                from anonymous_http import read_scope

                request = json.loads(line)
                nonce = request.pop("anonymous_invocation", None)
                with (read_scope(nonce, lambda frame: send(output, frame))
                      if nonce is not None else nullcontext()):
                    async with worker.plugin.delivery_gate:
                        if worker.plugin.shutdown_started:
                            raise Unsupported("worker is retiring")
                        reply = await worker.handle(request, player_write=lambda frame: send(output, frame))
            except Exception as exc:
                reply = {"error": error_code(exc)}
            send(output, reply)
    finally:
        from resource_broker import CLIENT

        try:
            if worker.reads is not None:
                worker.reads.close()
            if worker.plugin:
                await worker.plugin.stop()
        finally:
            if CLIENT is not None:
                CLIENT.close()
            if worker.reads is not None:
                await asyncio.to_thread(worker.reads.join)


class ProfileBusy(RuntimeError):
    pass


def claim_profile(data):
    """Keep the OS lock across plugin shutdown and executor/thread retirement."""
    data.mkdir(parents=True, exist_ok=True)
    handle = (data / ".worker.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            raise ProfileBusy from exc
        raise
    return handle


def main():
    # Keep even imports and native writes to stdout off the protocol stream.
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as output:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        try:
            configure_worker_architecture()
        except (OSError, UnsupportedWindowsArchitecture) as exc:
            report = {
                "error": "worker_architecture_unavailable",
                "phase": "startup",
                "type": type(exc).__name__,
            }
            if getattr(exc, "winerror", None) is not None:
                report["winerror"] = exc.winerror
            send(output, report)
            return
        if os.environ.pop("SAYU_WAIT_FOR_ACTIVATION", None) == "1":
            # The ORM is mandatory for every profile. Do not claim the data
            # directory, start a broker or run plugin code until promoted.
            import sqlmodel  # noqa: F401

            send(output, {"prepared": True})
            if sys.stdin.buffer.readline(64) != b'{"activate":true}\n':
                return
        try:
            lock = claim_profile(Path(sys.argv[2]).resolve())
        except (OSError, ProfileBusy) as exc:
            send(
                output,
                {
                    "error": "profile_busy"
                    if isinstance(exc, ProfileBusy)
                    else "profile_unavailable",
                    "phase": "startup",
                    "type": type(exc).__name__,
                },
            )
            return
        with lock:
            from resource_broker import activate

            resource_mode = getattr(game_profile, "PUBLIC_RESOURCES_ONLY", False)
            with (
                activate(Path(sys.argv[0]).resolve())
                if resource_mode
                else nullcontext()
            ):
                install_write_guard(Path(sys.argv[1]).resolve().parent, sys.argv[2])
                if resource_mode:
                    from resource_broker import CLIENT
                    from resource_httpx import static_httpx

                    with static_httpx(game_profile, CLIENT):
                        asyncio.run(serve(output))
                elif OFFLINE:
                    from offline_httpx import offline_httpx

                    with offline_httpx():
                        asyncio.run(serve(output))
                else:
                    asyncio.run(serve(output))


if __name__ == "__main__":
    main()
