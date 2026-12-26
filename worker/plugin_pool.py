"""Thread and constrained process decorators for one plugin generation."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context, copy_context
from functools import wraps
import inspect
from typing import ParamSpec, TypeVar

from port_errors import Unsupported
from plugin_pool_process import activate_process_pool as activate_process_pool, active_helper


# 0.12.6 propagates plugin ContextVars to both synchronous and async workers.
# Keep Loader capabilities task-local, including dynamically created session
# variables and the inbound frame kept in the adapter's closure.
_PRIVATE_CONTEXT = frozenset({
    "published_image_cache", "public_media_documents", "anonymous_read_invocation",
    "player_http_lease", "binding_owner", "account_enumeration", "adapter_frame",
    "history_delivery", "sayu_conversation", "sayu_command_prompts", "mys_account",
    "comparison_role", "plugin_orm_session", "plugin_suspended_databases",
    "plugin_orm_startup", "derived_field_issuance", "restart_job", "sayu_sign_grant",
    "status_inventory", "subscription_target", "private_static_read", "static_http_streams",
    "command_adapter_callback", "sayu_service_management", "command_reply",
    "confirmed_command_followup", "dispatched_callback", "gscore_outbound_binding",
    "gs_call_tool_direct_invoke", "command_aside_buffer", "gs_evidence_mark",
    "gs_evidence_requester", "run_image_state", "_AI_CALL_CONTEXT",
})


def _thread_context():
    context = Context()
    for variable, value in copy_context().items():
        if variable.name not in _PRIVATE_CONTEXT and not variable.name.startswith("gsuid_db_write_session_"):
            context.run(variable.set, value)
    return context


def install_pool(package):
    module = package("gsuid_core.pool")
    module.T = TypeVar("T")
    module.P = ParamSpec("P")
    executor = ThreadPoolExecutor(max_workers=10)
    helper = active_helper()

    def to_thread(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            def invoke():
                if not inspect.iscoroutinefunction(func):
                    return func(*args, **kwargs)
                loop = asyncio.new_event_loop()
                try:
                    asyncio.set_event_loop(loop)
                    return loop.run_until_complete(func(*args, **kwargs))
                finally:
                    asyncio.set_event_loop(None)
                    loop.close()

            return await asyncio.get_running_loop().run_in_executor(executor, _thread_context().run, invoke)

        return wrapper

    def to_process(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            if helper is None:
                raise Unsupported("plugin process pool requires an isolated child runtime")
            return await helper.call(func, wrapper, args, kwargs)

        return wrapper

    def shutdown_pools():
        executor.shutdown(wait=False, cancel_futures=True)
        if helper is not None:
            helper.stop()

    module.to_thread = module.run_in_thread_pool = to_thread
    module.to_process = to_process
    module.shutdown_pools = shutdown_pools
    return module
