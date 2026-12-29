"""Translate a supervised, notification-free restart to retirement of this worker only."""

import asyncio
from contextvars import ContextVar
from importlib import import_module
from pathlib import Path
import sys
import time

from port_errors import Unsupported

_job = ContextVar("restart_job", default=None)


def install_restart(package, runtime):
    import plugin_restart_guard as guard
    from plugin_bindings import _current
    from plugin_orm import _boot
    from gsuid_core.logger import logger
    from gsuid_core.i18n import t

    # Both modules contain generation-local state. Never reuse a previous
    # startup duration or report supervision just because an env var is set.
    for name in ("gsuid_core.startup_info", "gsuid_core.supervisor"):
        sys.modules.pop(name, None)
        import_module(name)
    supervisor = sys.modules["gsuid_core.supervisor"]

    def is_supervised():
        return runtime.request_restart is not None and runtime.orm.live()

    supervisor.is_supervised = is_supervised

    prefix = "gsuid_core.buildin_plugins.core_command.core_restart"
    root = package(prefix)
    module = package(prefix + ".restart")
    for name in (
        "parse_restart_timestamps", "filter_restart_timestamps", "restart_guard_path",
        "record_restart_and_allow", "RESTART_GUARD_WINDOW_SECONDS", "RESTART_GUARD_MAX_IN_WINDOW",
    ):
        setattr(module, name, getattr(guard, name))

    async def restart_genshinuid(event=None, is_send=True):
        if (sys.modules.get(prefix + ".restart") is not module or not runtime.orm.live()
                or runtime.shutdown_event.is_set() or runtime.request_restart is None
                or runtime.restart_pending or runtime.shutdown_started
                or _current.get() is not None):
            raise Unsupported("worker restart requires an active supervisor and lifecycle permission")
        boot = _boot.get()
        if boot is not None:
            boot.require()
        elif _job.get() != (runtime.scheduler, asyncio.current_task()):
            raise Unsupported("only an active startup hook or scheduler job can request recycling")
        if event is not None and is_send:
            raise Unsupported("restart notification requires host delivery authority")

        path = guard.restart_guard_path()
        if path.resolve() != path or (path.exists() and path.stat().st_nlink != 1):
            raise Unsupported("restart limiter requires private storage")
        if not guard.record_restart_and_allow(path, time.time()):
            logger.error(t("log.core.core_restart_throttled",
                           window_seconds=int(guard.RESTART_GUARD_WINDOW_SECONDS),
                           max_count=guard.RESTART_GUARD_MAX_IN_WINDOW))
            return
        runtime.restart_pending = True
        try:
            async with runtime.delivery_gate:
                if runtime.shutdown_event.is_set() or not runtime.orm.live():
                    raise Unsupported("worker retired while waiting for the active delivery")
                await runtime.shutdown_once()
                runtime.request_restart()
        finally:
            runtime.restart_pending = False

    module.restart_genshinuid = root.restart_genshinuid = restart_genshinuid


def supervision_request(directory, tag):
    """A fresh tag links this request to one staged process, never to a host command."""
    if tag is None:
        return None
    if len(tag) != 32 or bytes.fromhex(tag).hex() != tag:
        raise ValueError("invalid worker generation")
    marker = Path(directory) / (".recycle-" + tag)
    requested = False

    def request():
        nonlocal requested
        if not requested:
            with marker.open("xb"):
                pass
            requested = True

    return request
