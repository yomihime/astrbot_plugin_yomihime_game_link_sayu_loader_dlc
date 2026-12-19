"""Resolve the generated manifest's factories and capability audiences."""

from .player_sources import FORM_CAPABILITY


class PluginRegistry:
    def __init__(self, definitions):
        self._handlers = {}
        self._symbols = {}
        for key, (symbol, capabilities) in definitions.items():
            if (
                not symbol.isidentifier()
                or not symbol.endswith("Factory")
                or symbol == "Factory"
                or symbol in self._symbols
            ):
                raise ValueError("invalid or duplicate plugin factory")
            for operation, audience in capabilities.items():
                if audience not in ("public", "owner") or (
                    operation in ("account", "direct", FORM_CAPABILITY)
                    and audience != "owner"
                ):
                    raise ValueError("invalid capability audience")
            self._symbols[symbol] = key
            self._handlers[key] = dict(capabilities)

    def capabilities(self, key):
        return self._handlers[key]

    def factories(self, base):
        return {
            name: type(name, (base,), {"key": key, "__module__": base.__module__})
            for name, key in self._symbols.items()
        }
