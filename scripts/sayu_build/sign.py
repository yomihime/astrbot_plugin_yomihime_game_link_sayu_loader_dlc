"""Build current sign helpers with private account and scheduler boundaries."""

import ast
from hashlib import sha256
from pathlib import Path
from urllib.request import urlopen

from current_reference import COMMIT, REFERENCE
from sayu_build.image import BASE

SOURCE = "gsuid_core/utils/sign/sign.py"
DIGEST = "c31cb215a4540254ca6e142aa750a7c16cf6f0b18c4d1d57372928885f349a2b"


def verified_source(reference, name, digest, *, commit=None):
    if reference is not None and Path(reference).is_dir():
        stream = (Path(reference) / name).open("rb")
    else:
        origin = BASE if commit is None else f"https://raw.githubusercontent.com/Genshin-bots/gsuid_core/{commit}/"
        stream = urlopen(origin + name, timeout=30)
    with stream:
        data = stream.read(120_000)
    if sha256(data).hexdigest() != digest:
        raise ValueError(f"native source checksum mismatch: {name}")
    return data


def verified_sign(reference=REFERENCE):
    tree = ast.parse(verified_source(reference, SOURCE, DIGEST, commit=COMMIT))
    hooks = {
        node.name: node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
    }
    if set(hooks) != {
        "sign_error", "sign_in", "single_daily_sign", "daily_sign", "_try_refresh_cookie_for_sign",
    }:
        raise ValueError("unexpected native sign helpers")
    # The challenge service is not a host capability. Preserve the native
    # disabled response and reject an explicit request for that service.
    branch, = [
        node for node in ast.walk(hooks["sign_in"])
        if isinstance(node, ast.If) and any(
            isinstance(value, ast.Constant) and value.value == "CaptchaPass"
            for value in ast.walk(node.test)
        )
    ]
    branch.body = ast.parse("raise Unsupported('challenge service unavailable')").body
    # The pinned loop drains a single-item batch on each iteration. Keep
    # that await in the granting task instead of lending its owner to a child.
    daily = hooks["daily_sign"]
    calls = [
        node for node in ast.walk(daily)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "asyncio.gather"
    ]
    if len(calls) != 2:
        raise ValueError("unexpected native sign scheduling")
    for call in calls:
        call.func = ast.Name(id="_drain_batch", ctx=ast.Load())
    tree.body[:0] = ast.parse(
        "import sys as _sys\n"
        "from gsuid_core import app_life as _generation\n"
        "from port_errors import Unsupported\n"
        "from plugin_sign import drain_batch as _drain_batch, owner_batch as _owner_batch"
    ).body
    daily.body = [ast.With(
        items=[ast.withitem(context_expr=ast.parse("_owner_batch()", mode="eval").body)],
        body=daily.body,
    )]
    for fn in hooks.values():
        fn.body[:0] = ast.parse(
            "if _generation.retired or _sys.modules.get('gsuid_core.app_life') is not _generation:\n"
            "    raise Unsupported('activity generation has stopped')"
        ).body
    output = ast.unparse(ast.fix_missing_locations(tree))
    if "_pass(" in output:
        raise ValueError("unavailable challenge handler")
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
    return {
        "plugin_utils/sign/__init__.py": b"",
        "plugin_utils/sign/sign.py": (notice + output + "\n").encode(),
    }
