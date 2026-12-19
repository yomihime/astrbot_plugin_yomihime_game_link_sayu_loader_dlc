"""AI declarations use the native registry with no attached model or vector service."""

from pathlib import Path
import sys

from port_errors import Unsupported


def retire_ai(core):
    if core is None or sys.modules.get("gsuid_core.ai_core") is not core:
        return
    core.retired = True
    registry = sys.modules.get("gsuid_core.ai_core.agent_node.registry")
    if registry is not None:
        # Drop callbacks even if a plugin retained a reference to the old module.
        registry._NODES.clear()
        registry._SHADOWED_NODES.clear()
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


def install_ai(package, plugin):
    from gsuid_core.utils.plugins_config.gs_config import StringConfig

    prefix = "gsuid_core.ai_core"
    retire_ai(sys.modules.get(prefix))
    for name in tuple(sys.modules):
        if name.startswith(prefix + "."):
            del sys.modules[name]
    core = package(prefix, Path(__file__).parent / "plugin_ai_resources")
    core.retired = False

    def check():
        if core.retired or sys.modules.get(prefix) is not core:
            raise Unsupported("AI registry belongs to a stopped generation")

    def claim_node(node):
        check()
        if node.source != "plugin" or ((node.plugin or "").strip() and node.plugin != plugin):
            raise Unsupported("only the current plugin can register its own AI nodes")
        # Worker sources need not live under a directory named 'plugins'.
        node.plugin = plugin

    class AIConfig(StringConfig):
        def _check_backend(self, values):
            check()
            if self.CONFIG_PATH.name == "ai_config.json" and "enable" in values and values["enable"].data:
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
            if self.CONFIG_PATH.name == "ai_config.json" and key == "enable" and value:
                raise Unsupported("AI execution requires an authorized host backend")
            return super().set_config(key, value)

    core.check_active = check
    core.claim_node = claim_node
    core.AIConfig = AIConfig
