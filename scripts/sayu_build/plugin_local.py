"""Seal the plugin-local address helpers and the Ambr data declarations."""

import ast
from hashlib import sha256

from current_reference import COMMIT, REFERENCE
from sayu_build.help import _blob
from sayu_build.sign import verified_source


NOTICE = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt\n".encode()
AMBR = "gsuid_core/utils/api/ambr/utils.py"
AMBR_SHA256 = "8652db654ea71e70b5f30f0c57288382f57cc940474dcaa31c8deab06da86562"


def _ambr(reference):
    base = f"https://raw.githubusercontent.com/Genshin-bots/gsuid_core/{COMMIT}/"
    data = _blob(reference, AMBR, 160_000, base=base)
    if sha256(data).hexdigest() != AMBR_SHA256:
        raise ValueError("native Ambr declarations checksum mismatch")
    expected = {"GROW_CURVE_LIST": list, "WEAPON_GROW_CURVE": dict, "PROP_MAP": dict}
    for node in ast.parse(data).body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            raise ValueError("unexpected statement in Ambr data")
        target = node.targets[0]
        if not isinstance(target, ast.Name) or type(
            ast.literal_eval(node.value)
        ) is not expected.pop(target.id, None):
            raise ValueError("unexpected Ambr declaration")
    if expected:
        raise ValueError("incomplete Ambr declarations")
    return NOTICE + data


def _address_defaults(reference):
    # Inspect the pinned declaration without evaluating the rest of CORE_CONFIG.
    source = verified_source(
        reference,
        "gsuid_core/config.py",
        "cfb4c192ef848d3b8b70bbc48ea7062fc1511fc89f9884fab73e69e7d1a12dc0",
        commit=COMMIT,
    )
    (config,) = (
        node.value
        for node in ast.parse(source).body
        if isinstance(node, ast.AnnAssign)
        and getattr(node.target, "id", "") == "CORE_CONFIG"
    )
    (values,) = (
        ast.literal_eval(value)
        for key, value in zip(config.keys, config.values)
        if isinstance(key, ast.Constant) and key.value == "TRUSTED_IPS"
    )
    if not isinstance(values, list) or not all(isinstance(ip, str) for ip in values):
        raise ValueError("invalid native address defaults")
    return tuple(values)


def _security_manager(reference):
    source = verified_source(
        reference,
        "gsuid_core/security_manager.py",
        "067b87979f0432e2fb1832cc360b45b99d8f874f16461fac1460610cdd0f7a21",
        commit=COMMIT,
    )
    defaults = _address_defaults(reference)
    source = source.replace(
        b"from gsuid_core.config import core_config",
        b"from plugin_address_defaults import AddressDefaults as _AddressDefaults\n"
        + f"_address_defaults = _AddressDefaults({defaults!r})".encode(),
    ).replace(b"core_config.get_config", b"_address_defaults.get_config")
    return NOTICE + source


def _browser_policy(reference):
    """Keep the native disabled branch without provisioning host software."""
    source = verified_source(
        reference, "gsuid_core/utils/playwright_autofix.py",
        "ff8dfe727176d9f92ef6a9134d3f167077499c3879f60eea8a2289a7f3d1e7bd",
        commit=COMMIT,
    )
    tree = ast.parse(source)
    tree.body = [
        node for node in tree.body
        if getattr(node, "name", "") not in {"_expected_chromium", "_install_chromium"}
        and not (isinstance(node, ast.Import) and node.names[0].name in {"subprocess", "sys"})
        and getattr(node, "module", "") != "gsuid_core.pool"
    ]
    ensure, = [n for n in tree.body if getattr(n, "name", "") == "ensure_chromium"]
    probe = next(i for i, stmt in enumerate(ensure.body) if isinstance(stmt, ast.Try))
    if "_expected_chromium" not in ast.unparse(ensure.body[probe]):
        raise ValueError("unexpected browser provisioning boundary")
    ensure.body[probe:] = ast.parse(
        "from port_errors import Unsupported\n"
        "raise Unsupported('browser installation requires host provisioning')"
    ).body
    return NOTICE + (ast.unparse(tree) + "\n").encode()


def verified_plugin_local(reference=REFERENCE):
    return {
        "plugin_local_ports/security_manager.py": _security_manager(reference),
        "plugin_public_ports/ambr/utils.py": _ambr(reference),
        "plugin_utils/playwright_autofix.py": _browser_policy(reference),
    }
