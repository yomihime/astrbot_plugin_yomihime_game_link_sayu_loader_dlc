"""Public MysApi helpers. Only a complete host-authorized request can be signed."""

import hmac
import string

from plugin_mys import (  # noqa: F401 - public aliases used by dependent plugins
    BaseMysApi as _Base,
    _overseas_proof_intent as generate_os_ds,
    _query_proof_intent as get_ds_token,
    _unbound_signature,
    _web_proof_intent as get_web_ds_token,
    md5 as md5,
    random_hex as random_hex,
    random_text as random_text,
)
from port_errors import Unsupported

mys_version = _Base.mysVersion


def HMCASHA256(data: str, key: str):
    """Generic caller-supplied input and key, independent of issuer credentials."""
    return hmac.digest(key.encode("utf-8"), data.encode("utf-8"), "sha256").hex()


def gen_payment_sign(data):
    raise Unsupported("payment signing requires a host payment issuer")


def generate_passport_ds(q: str = "", b=None):
    raise Unsupported("passport signatures require a host login issuer")


def _random_str_ds(salt: str, sets: str = string.ascii_lowercase + string.digits,
                   with_body: bool = False, q: str = "", b=None):
    return _unbound_signature()


def _random_int_ds(salt: str, q: str = "", b=None):
    return _unbound_signature()
