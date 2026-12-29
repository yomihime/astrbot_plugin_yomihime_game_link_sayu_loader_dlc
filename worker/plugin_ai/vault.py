"""Read the operator's dedicated MCP key only for an authorized account command."""

import base64
from importlib import import_module
import json
import sys

from plugin_ai.store import owner
from port_errors import Unsupported


_NATIVE_BACKENDS = {
    "win32": ("keyring.backends.Windows", "WinVaultKeyring"),
    "darwin": ("keyring.backends.macOS", "Keyring"),
    "linux": ("keyring.backends.SecretService", "Keyring"),
}


class Vault:
    def __init__(self, profile):
        if (not profile.MODULE_ROUTE or profile.MCP_VAULT is not True
                or "account" not in profile.OWNER_WRITES or sys.platform not in _NATIVE_BACKENDS):
            raise Unsupported("MCP credentials require a private account command and a supported OS vault")
        self.route = profile.MODULE_ROUTE
        self.package = profile.PACKAGE
        module, backend = _NATIVE_BACKENDS[sys.platform]
        try:
            import_module("cryptography.fernet")
            self.backend = getattr(import_module(module), backend)
        except (AttributeError, ImportError) as exc:
            raise Unsupported("install the native keyring backend and cryptography in the private environment") from exc

    def __call__(self, adapter, actor, *, write):
        from cryptography.fernet import Fernet
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF

        grant = owner(write=write)
        if not grant.mcp_credentials or grant.adapter != adapter or grant.actor != actor:
            raise Unsupported("MCP vault grant does not match the active command")
        # A separate provisioned value per route. Never read AstrBot or GsCore
        # login data, generate replacement material, or try an alternate store.
        value = self.backend().get_password("Yomihime.SayuLoader.MCP." + self.route, "v1")
        if not value:
            raise Unsupported("no MCP vault entry for this module")
        root = base64.b64decode(value, altchars=b"-_", validate=True)
        if len(root) != 32 or base64.urlsafe_b64encode(root).decode("ascii") != value:
            raise Unsupported("invalid MCP vault entry")
        context = json.dumps(
            ["sayu-loader/mcp/v1", self.route, self.package, adapter, actor], separators=(",", ":")
        ).encode()
        derive = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=context)
        return Fernet(base64.urlsafe_b64encode(derive.derive(root)))
