"""Accept existing device attributes through the native cookie manager."""

from typing import Dict

from plugin_account_intake import IssuerUnavailable


async def deal_fp(data: Dict):
    from . import _native_device as device

    fp = device._first_non_empty(data, device._FP_KEYS)
    identifier = device._first_non_empty(data, device._DEVICE_ID_KEYS)
    if not (fp and identifier) and all(data.get(key, "").strip() for key in device._REQUIRED_DEVICE_KEYS):
        # Local validation is authoritative, but hardware enrollment needs
        # separate issuer consent. Refuse before generating identifiers.
        raise IssuerUnavailable()
    return await device.deal_fp(data)
