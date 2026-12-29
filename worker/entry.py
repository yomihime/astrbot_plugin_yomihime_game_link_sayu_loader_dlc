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
from port_errors import MissingPort, Unsupported
from game_profile import OFFLINE, PACKAGE, PREFIX, RUNTIME_MODE
from images import display_parts, prepare_owner_parts, prepare_public_parts
from plugin_runtime import PluginRuntime
from plugin_service_reads import serve_read
from player_sources import FORM_CAPABILITY
from sayu_api.delivery import delivery_scope
from sayu_api.replies import ordered_frames
from target_transport import current_reply
from service_settings import management_scope
from worker_architecture import (
    configure_worker_architecture,
    UnsupportedWindowsArchitecture,
)
from worker_storage import install_write_guard


class Worker:
    def __init__(self, source, data, *, inventory_admins=(), inventory_reader=None):
        self.source = source
        self.data = data
        grants = getattr(game_profile, "UPLOAD_GRANTS", ())
        uploads = None
        if grants:
            if OFFLINE or getattr(game_profile, "PUBLIC_RESOURCES_ONLY", False):
                raise Unsupported("uploads require an explicitly authorized online worker")
            from plugin_upload_transport import create_upload_service

            uploads = create_upload_service(grants)
        credentials = None
        if getattr(game_profile, "MCP_VAULT", False):
            from plugin_ai.vault import Vault

            credentials = Vault(game_profile)
        self.plugin = PluginRuntime(
            self.data, inventory_admins=inventory_admins, inventory_reader=inventory_reader,
            upload_service=uploads, mcp_credentials=credentials,
        )
        self.reads = None
        self.notifications = None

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
        if request.get("op") == "service_read":
            return await serve_read(self.plugin.sdk.supervisor, request)
        if request.get("op") == "notify_connect" and self.notifications is not None:
            from sayu_api.connection import connect_adapter

            adapter = request.get("adapter")
            if request.keys() != {"op", "adapter"} or not isinstance(adapter, str) or not adapter:
                raise Unsupported("invalid notification adapter")
            await connect_adapter(self.plugin.adapters, adapter, self.notifications)
            return {"connected": True}
        if request.get("op") == "inventory":
            from gsuid_core import server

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
            if server.has_pending_installs():
                # A requirement may embed a private index URL or local path.
                # Report only the deduplicated batch sizes and recovery action.
                report["dependency_changes"] = {
                    "install": len(set(server._pending_install)),
                    "update": len(set(server._pending_update)),
                    "action": "rebuild_private_environment",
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
        with delivery_scope(
            game_profile, request, player_write=player_write, conversation=conversation,
            reads=self.reads, saved_reads=self.plugin.saved_reads,
        ):
            route = current_reply()
            if route is not None and route.ordered and route.receiver:
                from sayu_api.connection import bind_adapter

                await bind_adapter(self.plugin.adapters, route, self.notifications)
            parts = await sayu_compat.dispatch(
                request["text"], attachments=request.get("attachments", ()), **event
            )
            if parts is sayu_compat.HANDLED_NO_OUTPUT:
                return {"handled_no_output": True}
            frames = ordered_frames(current_reply(), parts)
            if frames is not None:
                return {"frames": frames}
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
    if isinstance(exc, (ImportError, MissingPort, Unsupported)):
        return "missing_port"
    return "upstream_error"


async def serve(output, endpoint=None):
    if endpoint is None:
        return await _serve(output, None)
    from plugin_notifications import Notifications

    notifications = Notifications(*await asyncio.open_connection(sock=endpoint))
    try:
        await _serve(output, notifications)
    finally:
        await notifications.close()


async def _serve(output, notifications):
    if OFFLINE or getattr(game_profile, "PUBLIC_RESOURCES_ONLY", False):
        from worker_storage import install_offline_guard

        install_offline_guard()
    worker = Worker(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
    worker.notifications = worker.plugin.scheduler._notifications = notifications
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
            limit = 6 * 1024 * 1024
            line = await asyncio.to_thread(sys.stdin.buffer.readline, limit + 1)
            if not line:
                break
            if not line.endswith(b"\n") or len(line) > limit:
                raise ValueError("invalid request frame")
            try:
                from anonymous_http import read_scope

                request = json.loads(line)
                if len(line) > 16384:
                    envelope = {k: v for k, v in request.items() if k != "attachments"}
                    if not request.get("attachments") or len(
                        json.dumps(envelope, ensure_ascii=False).encode("utf-8")
                    ) >= 16384:
                        raise ValueError("oversized command envelope")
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
        endpoint = None
        if getattr(game_profile, "NOTIFICATIONS", False):
            from plugin_notifications import receive_socket

            endpoint = receive_socket()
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
            from plugin_pool import activate_process_pool
            from resource_broker import activate

            resource_mode = getattr(game_profile, "PUBLIC_RESOURCES_ONLY", False)
            archive = Path(sys.argv[0]).resolve()
            source = Path(sys.argv[1]).resolve()
            with (
                activate_process_pool(archive, source, PACKAGE, candidates=game_profile.PROCESS_CANDIDATES),
                activate(archive) if resource_mode else nullcontext(),
            ):
                install_write_guard(source.parent, sys.argv[2])
                if resource_mode:
                    from resource_broker import CLIENT
                    from resource_httpx import static_httpx

                    with static_httpx(game_profile, CLIENT):
                        asyncio.run(serve(output, endpoint))
                elif OFFLINE:
                    from offline_httpx import offline_httpx

                    with offline_httpx():
                        asyncio.run(serve(output, endpoint))
                else:
                    asyncio.run(serve(output, endpoint))


if __name__ == "__main__":
    main()
