"""Read-only native address defaults for caller-supplied plugin objects."""

from collections.abc import Callable
from dataclasses import dataclass, field

from plugin_data_store import storage_lifetime
from port_errors import Unsupported


@dataclass(frozen=True)
class AddressDefaults:
    addresses: tuple[str, ...]
    _check: Callable[[], None] = field(
        default_factory=storage_lifetime, init=False, repr=False
    )

    def get_config(self, key: str) -> list[str]:
        self._check()
        if key != "TRUSTED_IPS":
            raise Unsupported("only plugin address defaults are available")
        return list(self.addresses)
