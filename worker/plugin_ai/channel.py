"""Bind a plugin's SDK catalog and wire calls to its existing local AI grants."""

import asyncio

from plugin_ai.catalog import require_management
from plugin_ai.store import check_tool_context, has_task_owner
from port_errors import Unsupported


class CatalogChannel:
    """Caller-supplied RPC functions are not host-issued credentials."""

    def __init__(self, ports):
        self.ports = ports
        self.epoch = 0

    def change(self, plugin):
        if not plugin or self.ports.owner(plugin) != plugin:
            raise Unsupported("catalog owner required")
        require_management()

    def revoke(self, plugin):
        self.change(plugin)
        self.epoch += 1

    def bind(self, plugin, caller):
        from gscore_sdk.wire.rpc_frames import InvokeToolDone, InvokeTriggerDone
        from gsuid_core.ai_core import check_local_tools
        from gsuid_core.runtime_bridge.spool import unlink_spool_blob

        self.change(plugin)
        check_local_tools()
        epoch = self.epoch

        async def invoke(frame, **kwargs):
            check_local_tools()
            if self.epoch != epoch:
                raise Unsupported("catalog has been unmounted")
            result = await caller(frame, **kwargs)
            accepted = False
            try:
                check_local_tools()
                if self.epoch != epoch:
                    raise Unsupported("catalog was removed during the call")
                if (isinstance(result, (InvokeToolDone, InvokeTriggerDone))
                        and result.invoke_id != getattr(frame, "invoke_id", None)):
                    raise Unsupported("RPC response belongs to another invocation")
                accepted = True
                return result
            finally:
                # A rejected response never reaches the native media decoder.
                if isinstance(result, InvokeToolDone) and not self.ports.retired and (not accepted or not result.ok):
                    refs = list(result.result_message_blobs.values())
                    if result.result_blob is not None:
                        refs.append(result.result_blob)
                    if result.tool_return is not None:
                        refs.extend(result.tool_return.blobs)
                    for ref in refs:
                        await unlink_spool_blob(ref, plugin_name=plugin)

        return invoke

    def slot(self, plugin, task_id):
        # The wire protocol carries no YGL identity. A verified plan slot
        # belongs only to the task and private partition that entered it.
        return asyncio.current_task(), self.ports.partition(), self.ports.owner(plugin), task_id

    def service(self, capability):
        from gsuid_core.ai_core import check_local_tools
        from gsuid_core.ai_core.gate import is_ai_enabled, require_ai_enabled
        from plugin_ai import retrieval

        if not is_ai_enabled() or capability == "worker_ai_rpc:understand_image":
            # The offline AI grant does not include a vision model.
            require_ai_enabled(capability)
        check_local_tools()
        sync = capability == "worker_sync_knowledge"
        if sync:
            require_management()
        if sync or capability == "worker_ai_rpc:query_knowledge":
            client = retrieval.client()
            if client is None or retrieval.embedding_model() is None:
                raise Unsupported("knowledge RPC requires a local collection and its embedding provider")
            retrieval.checked(client, write=sync)

    def image(self, plugin, path):
        if path.lower().startswith(("https://", "http://")):
            self.ports.validate_url(path)
        elif path:
            self.ports.check_path(plugin, path)


def check_context(ctx, required_pm=None):
    from gsuid_core.ai_core import check_local_tools
    from target_transport import current_reply, require_reply

    check_local_tools()
    deps = ctx.deps
    ev = deps.ev
    if deps.extra.get("act_as_user_id"):
        raise Unsupported("RPC cannot assume a different identity")
    if has_task_owner():
        check_tool_context(ctx, write=False)
    route = current_reply()
    if route is None:
        level = 6 if ev is None else ev.user_pm
        if deps.bot is not None or deps.allow_user_outbound or type(level) is not int or level < 6:
            raise Unsupported("RPC requires an active command for privileged or outbound tools")
    else:
        if ev is None:
            raise Unsupported("RPC requires the current command event")
        require_reply(route, ev, ev.user_type, ev.group_id or ev.user_id)
        level = ev.user_pm
        minimum = {"owner": 2, "admin": 3}.get(route.group_role, 6)
        if type(level) is not int or level < minimum:
            raise Unsupported("RPC privileges exceed this command's grant")
    if required_pm is not None and level > required_pm:
        raise Unsupported("RPC tool requires a higher permission level")


def check_trigger(service, ctx, replay):
    from gsuid_core.ai_core import authorize_trigger

    check_context(ctx)
    if service is None:
        raise Unsupported("remote trigger requires a registered service")
    authorize_trigger(service, ctx.deps, replay)
