"""Plugin declarations and explicit local tool calls, without a host model."""

from pathlib import Path
import sys

from port_errors import Unsupported


class LocalAgentLog:
    """Track lifecycle and history changes without storing any prompt or message."""

    def __init__(self, **metadata):
        self.closed = False
        self.emissions = 0
        self.history_resets = 0

    def log_proactive_emission(self, **entry):
        if not self.closed:
            self.emissions += 1

    def log_history_reset(self, reason, counts):
        if not self.closed:
            self.history_resets += 1

    def close(self):
        self.closed = True


def retire_ai(core):
    if core is None or sys.modules.get("gsuid_core.ai_core") is not core:
        return
    from plugin_ai.retrieval import retire
    retire(core)
    core.retired = True
    cipher = vars(core).pop("_mcp_cipher", None)
    if cipher is not None:
        cipher.retire()
    media = sys.modules.get("gsuid_core.ai_core.mcp.utils")
    if media is not None and "_media_files" in vars(media):
        media._media_files.close()
    vars(core).get("_private_models", {}).clear()
    observer = sys.modules.get("gsuid_core.ai_core.memory.observer")
    if observer is not None and "_observations" in vars(observer):
        observer._observations.retire()
    # A plugin can retain an old module or an alias to a callback table.
    for module, tables in (
        ("configs.models", "_MODEL_HTTP_CLIENTS _MODEL_HTTPX2_CLIENTS _MODEL_CLIENT_GENERATIONS _VERTEX_CREDENTIALS_CACHE"),
        ("configs.openai_wire", "_FACTS DETECTED_CUMULATIVE_URLS"),
        ("configs.anthropic_wire", "_FACTS"),
        ("agent_node.registry", "_NODES _SHADOWED_NODES"),
        ("agent_node.tool_packs", "_STATIC_PACKS"),
        ("entity_index", "_SURFACE_INDEX _SCAN_ORDER"),
        ("tool_health", "_HEALTH _FROZEN_CALLS"),
        ("peer_bot", "_DYADIC _WINDOW_BOTS"),
        ("persona.resource", "_voice_anchor_cache _tone_marker_cache"),
        ("persona.appearance", "_HASH_INDEX"),
        ("persona.mood", "_mood_states"),
        ("background_tools", "_INFLIGHT _WATCHERS"),
        ("hooks.registry", "_REGISTRY"),
        ("trigger_bridge", "_MCP_TRIGGER_REGISTRY"),
        ("kits.registry", "_KITS _OCCUPANTS"),
        ("register", "_TOOL_REGISTRY _AI_REGISTER_HOOKS _EXECUTED_AI_REGISTER_HOOKS "
                     "_ENTITIES _IMAGE_ENTITIES _MANUAL_ENTITIES _ALIASES _PLUGIN_ALIAS_OWNERSHIP service_changed_at"),
        ("rag.embedding_registry", "_EXTERNAL_PROVIDERS"),
        ("agent_node.semantic_routing", "_NODE_VECTORS _NODE_TEXT_FINGERPRINTS"),
        ("mcp.server", "_mcp_token_verifiers _mcp_event_enrichers _mcp_export_filters"),
        ("mcp.startup", "_mcp_clients"),
        ("approval.models", "_scope"),
        ("statistics.manager", "_private_counters"),
        ("budget.manager", "_ledgers"),
        ("planning.kanban", "_TASK_NODE_LOCKS _ROOT_REFRESH_LOCKS"),
        ("planning.kanban_tools", "_partitions"),
        ("capability_agents.evaluator", "_partitions"),
        ("journal.storage", "_scope"),
        ("memory.retrieval.relevance", "_segmenter"),
        ("skills.resource", "skills disabled_skills plugin_skill_dirs skill_source_plugin"),
        ("approval.center", "_CATEGORIES"),
        ("evidence.providers", "_MCP_PRIVATE_SERVICES"),
        ("buildin_tools.chart_svg", "_RENDERED_CHART_SVGS"),
        ("buildin_tools.dynamic_tool_discovery", "_unbound_gaps"),
    ):
        registry = sys.modules.get("gsuid_core.ai_core." + module)
        if registry is not None:
            for name in tables.split():
                table = vars(registry).get(name)
                if table is not None:
                    table.clear()
    approvals = sys.modules.get("gsuid_core.ai_core.approval.center")
    if approvals is not None:
        approvals._FULL_ACCESS_RESOLVER = None
    attribution = sys.modules.get("gsuid_core.ai_core.configs.attribution")
    if attribution is not None:
        attribution._resolver = None
    lexical = sys.modules.get("gsuid_core.ai_core.rag.tool_lexical")
    if lexical is not None:
        lexical._INDEX = None
    embedding = sys.modules.get("gsuid_core.ai_core.rag.embedding.base")
    if embedding is not None:
        for pool in ("_EMBED_EXECUTOR", "_EMBED_BATCH_EXECUTOR"):
            executor = vars(embedding).get(pool)
            if executor is not None:
                executor.shutdown(wait=False, cancel_futures=True)
    shell = sys.modules.get("gsuid_core.ai_core.rag.shell")
    if shell is not None:
        # GsCore's disabled RAG imports install a finder. Only retire this
        # generation's finder, never unrelated import hooks.
        finder = vars(shell).get("_RagShellFinder")
        if finder is not None:
            sys.meta_path[:] = [item for item in sys.meta_path if type(item) is not finder]


def install_ai(package, plugin, *, source):
    from plugin_ai.skills import SkillFiles
    from gsuid_core.utils.plugins_config.gs_config import StringConfig

    prefix = "gsuid_core.ai_core"
    retire_ai(sys.modules.get(prefix))
    for name in tuple(sys.modules):
        if name.startswith(prefix + "."):
            del sys.modules[name]
    core = package(prefix, Path(__file__).parent.parent / "plugin_ai_resources")
    core.retired = False
    profile = sys.modules.get("game_profile")
    local_tools = (
        getattr(profile, "LOCAL_AI_TOOLS", False) is True
        and profile.OFFLINE is True and profile.PACKAGE == plugin
    )

    def check():
        if core.retired or sys.modules.get(prefix) is not core:
            raise Unsupported("AI registry belongs to a stopped generation")

    async def resume(awaitable):
        result = await awaitable
        check()
        return result

    def require_default_persona(persona_name):
        """Allow default hints and private roles, never a host persona's files."""
        check()
        if not persona_name:
            return
        from gsuid_core.utils.path_safety import is_safe_filename
        from plugin_ai.persona import directory, existing

        if is_safe_filename(persona_name) and directory(persona_name).exists():
            existing(persona_name)

    def bind_tool_bot(bot, event):
        """Preserve the command's authorized reply queue on a local tool call."""
        from gsuid_core.bot import Bot
        from target_transport import require_reply

        check()
        if not isinstance(bot, Bot):
            return bot
        if getattr(bot, "_retired", True):
            raise Unsupported("tool bot belongs to a completed command")
        if bot._reply_route is not None:
            require_reply(bot._reply_route, event, event.user_type, event.group_id or event.user_id)
            return bot
        if bot._interaction is not None or bot._dispatched:
            raise Unsupported("cannot rebind an interactive tool bot")
        return Bot(bot.bot, event)

    def check_local_tools():
        check()
        from gsuid_core.ai_core.configs.ai_config import ai_config

        if not local_tools or not ai_config.get_config("enable").data:
            raise Unsupported("local AI tool execution is disabled")

    def authorize_trigger(service, deps, replay=None):
        from sayu_api.dispatch import _sv_authorized
        from target_transport import current_reply, require_reply

        check_local_tools()
        event = deps.ev
        route = current_reply()
        if route is None:
            from plugin_bindings import _current
            from plugin_restart import _job

            # A detached sub-agent can collect a public handler's output.
            # Its synthetic Event confers no identity or administrative role.
            if (deps.bot is not None or deps.allow_user_outbound or _current.get() is not None
                    or _job.get() is not None or deps.extra.get("act_as_user_id")):
                raise Unsupported("a trigger tool requires an active command")
            level = 6
            if replay is not None:
                replay.user_pm = level
        else:
            require_reply(route, event, event.user_type, event.group_id or event.user_id)
            level = event.user_pm
            minimum = {"owner": 2, "admin": 3}.get(route.group_role, 6)
            if type(level) is not int or level < minimum:
                raise Unsupported("a trigger tool cannot elevate command privileges")
            if replay is not None and (not route.matches(replay) or replay.user_pm != level):
                raise Unsupported("a trigger tool cannot impersonate another user")
        if not _sv_authorized(service, event, level, mapped=False):
            raise Unsupported("trigger tool outside the current service policy")

    def claim_node(node):
        from plugin_ai.catalog import is_catalog_node
        from plugin_ai.planning import is_profile

        check()
        if is_catalog_node(node) or is_profile(node, plugin):
            return
        if node.source != "plugin" or ((node.plugin or "").strip() and node.plugin != plugin):
            raise Unsupported("only the current plugin can register its own AI nodes")
        # Worker sources need not live under a directory named 'plugins'.
        node.plugin = plugin

    class AIConfig(StringConfig):
        def __init__(self, config_name, CONFIG_PATH, config_list):
            if local_tools and not isinstance(CONFIG_PATH, list) and Path(CONFIG_PATH).name == "ai_config.json":
                # A saved, explicit disabled setting still wins on reload.
                from copy import deepcopy

                config_list = deepcopy(config_list)
                config_list["enable"].data = True
            super().__init__(config_name, CONFIG_PATH, config_list)

        def _check_backend(self, values):
            check()
            if (not local_tools and self.CONFIG_PATH.name == "ai_config.json"
                    and "enable" in values and values["enable"].data):
                raise Unsupported("AI execution requires an authorized host backend")

        def __getitem__(self, key):
            self._check_backend(self._values)
            return super().__getitem__(key)

        def get_config(self, key, default_value=None):
            check()
            item = super().get_config(key, default_value)
            # Outside management scope StringConfig returns a copy. Reflect
            # registered choices without granting write access to the profile.
            if self.CONFIG_PATH.name == "ai_config.json" and key == "embedding_provider":
                registry = sys.modules.get(prefix + ".rag.embedding_registry")
                if registry is not None:
                    for name in registry.list_external_providers():
                        if name not in item.options:
                            item.options.append(name)
            return item

        def _read(self):
            check()
            values = super()._read()
            self._check_backend(values)
            return values

        def write_config(self):
            self._check_backend(self._values)
            return super().write_config()

        def sort_config(self):
            self._check_backend(self._values)
            return super().sort_config()

        def set_config(self, key, value):
            check()
            if not local_tools and self.CONFIG_PATH.name == "ai_config.json" and key == "enable" and value:
                raise Unsupported("AI execution requires an authorized host backend")
            return super().set_config(key, value)

    core.check_active = check
    core.check_local_tools = check_local_tools
    core.local_tools = local_tools
    core.authorize_trigger = authorize_trigger
    core.skill_files = SkillFiles(source, plugin, check)
    core.resume = resume
    core.require_default_persona = require_default_persona
    core.bind_tool_bot = bind_tool_bot
    core.claim_node = claim_node
    core.AIConfig = AIConfig
