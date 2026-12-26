"""Public endpoint and region declarations used by the account request base."""

import re

from plugin_mys import BaseMysApi  # noqa: F401
from plugin_account_intake import LEGACY_SHARED_FAKE_FP  # noqa: F401
from gsuid_core.utils.database.utils import SERVER as RECOGNIZE_SERVER, SR_SERVER, ZZZ_SERVER  # noqa: F401
from .api import GET_FP, SAVE_DEVICE, DEVICE_LOGIN, ApiEndpoint  # noqa: F401
from .tools import random_hex, mys_version, get_ds_token, generate_os_ds, get_web_ds_token  # noqa: F401


_SENSITIVE_DEBUG_KEYS = frozenset({
    "stoken", "stoken_v2", "token", "cookie_token", "cookie_token_v2", "ltoken", "ltoken_v2",
    "ticket", "authkey", "login_ticket", "email", "mobile",
})
_COOKIE_SECRET_RE = re.compile(
    r"(?i)\b(stoken|stoken_v2|cookie_token|cookie_token_v2|ltoken|ltoken_v2|login_ticket)=([^;\s]+)"
)


def _redact_debug_value(value: object) -> object:
    """Match the GsCore dc76579f nested diagnostic formatter (GPL-3.0)."""
    if isinstance(value, list):
        return [_redact_debug_value(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        name = key.lower() if isinstance(key, str) else ""
        if name in _SENSITIVE_DEBUG_KEYS and isinstance(item, str) and item:
            result[key] = "***"
        elif name == "cookie" and isinstance(item, str):
            result[key] = _COOKIE_SECRET_RE.sub(r"\1=***", item)
        else:
            result[key] = _redact_debug_value(item)
    return result
