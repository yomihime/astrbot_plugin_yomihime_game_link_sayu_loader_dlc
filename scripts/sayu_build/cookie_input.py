"""Package the complete native account validator and its private command registration."""

import ast

from sayu_build.sign import verified_source
from current_reference import REFERENCE, COMMIT


COOKIE = "gsuid_core/utils/cookie_manager/add_ck.py"
BUILTIN = "gsuid_core/buildin_plugins/core_command/"
GENERATED = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0. See licenses/gsuid_core-COPYING.txt.\n"


def _render(prelude, statements):
    return (
        GENERATED
        + prelude
        + "\n"
        + "\n\n".join(ast.unparse(statement) for statement in statements)
        + "\n"
    ).encode("utf-8")


def _compat_helpers():
    source = verified_source(
        REFERENCE, "gsuid_core/utils/_mihoyo_compat.py",
        "d68b38123746d5c0798eeadecddabf4270486c60595ddb887d73c765a1e76051",
        commit=COMMIT,
    )
    # Keep resolution, including caller-sensitive warnings, verbatim. The host
    # owns table creation and may never open a process-global account database.
    keep = {
        "reset_mihoyo_compat_warnings", "get_core_mihoyo_api", "get_legacy_conflict_provides",
        "_detect_caller_module", "warn_mihoyo_compat", "resolve_mihoyo_symbol",
        "resolve_mihoyo_sub_symbol", "legacy_pass_config_exists",
        "register_legacy_mihoyo_compat_on_startup",
        "register_legacy_mihoyo_compat_on_startup_async",
    }
    nodes = [
        node for node in ast.parse(source).body
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign))
        or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in keep
    ]
    # Like native, a loaded legacy model module is already sufficient.
    # Never search for a process-wide SQLite database outside this profile.
    nodes.extend(ast.parse(
        "def has_legacy_mihoyo_db_tables() -> bool:\n"
        "    return _LEGACY_MODELS_MOD in sys.modules\n"
    ).body)
    return _render("", nodes)


def _account_methods(source, digest, public_class, methods, prelude):
    """Publish the pinned request builders on the worker's transport-aware classes."""
    raw = verified_source(REFERENCE, "gsuid_core/utils/api/mys/" + source,
                          digest, commit=COMMIT)
    cls, = [n for n in ast.parse(raw).body if isinstance(n, ast.ClassDef) and n.name == public_class]
    selected = [n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and n.name in methods]
    if {n.name for n in selected} != methods:
        raise ValueError("account method set changed")
    # Keep staticmethod descriptors and annotate each method with its public
    # class. No raw HTTP clients, signing implementations or login UI are copied.
    lines = [prelude, "from plugin_mys import " + public_class]
    for node in selected:
        name = node.name
        node.decorator_list, decorators = [], node.decorator_list
        lines.extend([ast.unparse(node), f"{name}.__qualname__ = '{public_class}.{name}'"])
        if decorators:
            if [ast.unparse(d) for d in decorators] != ["staticmethod"]:
                raise ValueError("unexpected account method wrapper")
            lines.append(f"{public_class}.{name} = staticmethod({name})")
        else:
            lines.append(f"{public_class}.{name} = {name}")
        lines.append(f"del {name}")
    return _render("\n".join(lines), [])


def verified_account_api():
    return {
        "plugin_mys_schema/pass_request.py": _account_methods(
            "pass_request.py", "bb81c863633873d723dbd9cd1df3b73396408ce3baa7da7815c3741e4b5808e0",
            "PassMysApi", {"get_upass_link", "get_bbs_upass_link", "get_header_and_vl"},
            "from typing import Dict, Union\n"
            "from .base_request import BaseMysApi\n"
            "from .api import VERIFY, BBS_VERIFY, VERIFICATION, BBS_VERIFICATION\n"
            "from .tools import get_ds_token",
        ),
        "plugin_mys_schema/account_request.py": _account_methods(
            "account_request.py", "07f8eab5b35f7a07923f2ab7605b82e01361771deaa05ab60365348fad077f6e",
            "AccountMysApi", {"create_qrcode_url", "create_hyp_qrcode_url", "check_qrcode",
                              "check_hyp_qrcode", "_extract_exchange_token"},
            "import random, uuid\nfrom string import ascii_letters, digits\n"
            "from typing import Dict, Union, cast\nfrom .pass_request import PassMysApi\n"
            "from .api import EXCHANGE_TOKEN, CREATE_AUTH_TICKET_BY_GAME_BIZ, LOGIN_BY_AUTH_TICKET\n"
            "from .models import BbsStokenInfo",
        ),
    }


def _qr_proxy(reference):
    """Keep the upstream compatibility resolver, poller and response mapping."""
    source = verified_source(
        reference, "gsuid_core/utils/cookie_manager/qrlogin.py",
        "7d0aa285628c1ee72271d3871917836293232194dfe53f3f7765f8edf65c2183",
        commit=COMMIT,
    )
    nodes = {
        node.name: node for node in ast.parse(source).body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    login = nodes["_legacy_qrcode_login"]
    path, = [
        stmt for stmt in login.body
        if isinstance(stmt, ast.Assign) and getattr(stmt.targets[0], "id", "") == "path"
    ]
    # The native module lives in a read-only archive. Never use an actor
    # identifier as a path component or reuse another invocation's file.
    login.body.remove(path)
    login.args.kwonlyargs.append(ast.arg(arg="path"))
    login.args.kw_defaults.append(None)
    return _render(
        "from __future__ import annotations\n"
        "import asyncio\n"
        "from typing import Any, Literal, Tuple, Union\n"
        "from gsuid_core.bot import Bot\n"
        "from gsuid_core.i18n import t\n"
        "from gsuid_core.logger import logger\n"
        "from gsuid_core.models import Event\n"
        "from gsuid_core.segment import MessageSegment\n"
        "from gsuid_core.utils.cookie_manager.qrlogin import get_qrcode_base64",
        [nodes["_legacy_refresh"], login],
    )


def verified_cookie_input(reference=REFERENCE):
    cookie = verified_source(
        reference,
        COOKIE,
        "8dcb379c779826be92966d06029d51bf3d63761ceecd2cb2e4f567c7d13c6293", commit=COMMIT,
    )
    intake = next(
        node
        for node in ast.parse(cookie).body
        if getattr(node, "name", None) == "_deal_ck"
    )
    lines = cookie.decode("utf-8").splitlines(keepends=True)
    original = "".join(lines[intake.lineno - 1 : intake.end_lineno])
    formatter = next(
        node for node in ast.parse(cookie).body
        if isinstance(node, ast.FunctionDef) and node.name == "build_cn_account_cookie"
    )
    # The native success description includes credentials. Only literal failure
    # messages are safe to display until the host can project issuer outcomes.
    literal_errors = sorted(
        {
            node.value.value
            for node in ast.walk(intake)
            if isinstance(node, ast.Return)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        }
    )

    plugin = ast.parse(
        verified_source(
            reference,
            BUILTIN + "__init__.py",
            "7eadbf3ad5729279014ecfd4187f3cede527a0b3c2cac7b0523fe20cb9b025d6", commit=COMMIT,
        )
    )
    device = verified_source(
        REFERENCE, "gsuid_core/utils/cookie_manager/add_fp.py",
        "69a4d9d3ee4696f4909409f501d9457623bc621a8426339b9b34918bb454a8ff", commit=COMMIT,
    )
    request = ast.parse(verified_source(
        REFERENCE, "gsuid_core/utils/api/mys/base_request.py",
        "b4856378f4ee5af9d842ca8cff7ef6eba40b70023e552ecd3fdd0510ffca7973", commit=COMMIT,
    ))
    sdk = next(n for n in request.body if isinstance(n, ast.AnnAssign) and n.target.id == "_ANDROID_SDK_MAP")
    base = next(n for n in request.body if isinstance(n, ast.ClassDef) and n.name == "BaseMysApi")
    login_method = next(n for n in base.body if getattr(n, "name", None) == "device_login_and_save")
    # Preserve the native static request fields. Issuer-owned entropy, proofs
    # and credentials must never appear in the public request projection.
    fields = [n for n in login_method.body if isinstance(n, ast.AnnAssign)
              and n.target.id in ("body", "header")]
    if len(fields) != 2:
        raise ValueError("unrecognized device application")
    for node in fields:
        pairs = [(k, v) for k, v in zip(node.value.keys, node.value.values, strict=True)
                 if k.value not in ("DS", "Cookie", "registration_id")]
        node.value.keys = [k for k, _ in pairs]
        node.value.values = [v for _, v in pairs]
    profile = ast.parse(
        "def application(self, device_id, device_fp, device_info):\n"
        "    brand, model_name, sys_version, _ = self._parse_device_info(device_info)\n"
        "    os_version = _ANDROID_SDK_MAP.get(sys_version, '34')\n"
        "    return body, header"
    ).body[0]
    profile.body[-1:-1] = fields
    login = ast.parse(verified_source(
        REFERENCE, BUILTIN + "user_login/__init__.py",
        "fa6b18666177cc69d37e69b9e3a194f4d138e24c57076b45f394a85057ca4d2b",
        commit=COMMIT,
    ))
    # Follow the new registration function rather than duplicating its keywords.
    # Profile refresh also requires a private inventory lease at invocation.
    register = next(node for node in login.body
                    if getattr(node, "name", None) == "_register_legacy_mihoyo_commands")
    services = [
        node for node in register.body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in ("sv_core_user_config", "sv_core_user_add", "sv_core_user_addck")
    ]
    handlers = [
        node for node in login.body if isinstance(node, ast.AsyncFunctionDef)
        and node.name in ("_send_help", "send_add_ck_msg", "send_refresh_ck_msg",
                          "send_refresh_all_ck_msg", "send_add_device_msg")
    ]
    registrations = [
        node for node in register.body
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Call)
        and node.value.args and isinstance(node.value.args[0], ast.Name)
        and node.value.args[0].id in {handler.name for handler in handlers}
    ]
    if (len(services), len(handlers), len(registrations)) != (3, 5, 5):
        raise ValueError("native account intake handlers missing")
    refresh_source = cookie.decode("utf-8")
    refresh = {
        node.name: ast.get_source_segment(refresh_source, node)
        for node in ast.parse(refresh_source).body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name in ("get_ck_by_stoken", "get_ck_by_all_stoken", "refresh_ck_by_uid_list")
    }
    account = ast.parse(verified_source(
        reference, BUILTIN + "core_user/__init__.py",
        "d627e42d97e550aa806738e8d3825c20c2ef36861abcbdf40db2cbc24f7d3627", commit=COMMIT,
    ))
    # Only expose the owner query. The neighbouring direct-send service
    # requires an independent target-delivery grant.
    card = [
        node for node in account.body
        if (isinstance(node, ast.ImportFrom)
            and node.module not in {"gsuid_core.gss", "gsuid_core.segment"})
        or (isinstance(node, ast.Assign) and node.targets[0].id == "core_user_info")
        or (isinstance(node, ast.AsyncFunctionDef) and node.name == "send_bind_card")
    ]
    drawing = verified_source(
        REFERENCE, BUILTIN + "core_user/draw_user_card.py",
        "d22565ab097d035f792e481b453a0276b610795dd2069ac566bd52a351033326",
        commit=COMMIT,
    )
    path = b'TEXT_PATH = Path(__file__).parent / "texture2d"'
    if drawing.count(path) != 1 or len(card) != 8:
        raise ValueError("native binding card source mismatch")
    return {
        "plugin_utils/_mihoyo_compat.py": _compat_helpers(),
        "plugin_public_ports/mys_api.py": GENERATED.encode() + verified_source(
            reference, "gsuid_core/utils/api/mys_api.py",
            "4540879db0c6a922baad5c3537301f96b88e688e38e9321100c28ca66ac29e19",
            commit=COMMIT,
        ),
        "native_account_services/core_command/core_user/__init__.py": _render("", card),
        "native_account_services/core_command/core_user/draw_user_card.py": (
            GENERATED.encode() + drawing.replace(
                path, b"from gsuid_core.utils.image import ACCOUNT_TEXTURE_PATH as TEXT_PATH"
            )
        ),
        "plugin_cookie_manager/_native_device.py": GENERATED.encode() + device,
        "device_application.py": _render(
            "from typing import Dict", [sdk, profile]
        ),
        "plugin_cookie_manager/_native_qr.py": _qr_proxy(reference),
        "plugin_cookie_manager/_native_refresh.py": (
            GENERATED
            + "from typing import Dict, Optional\n"
            + "from gsuid_core.utils.database.models import GsUser\n"
            + "from ._native_input import _deal_ck\n"
            + refresh["refresh_ck_by_uid_list"]
            + "\n"
        ).encode("utf-8"),
        "plugin_cookie_manager/_native_owner_refresh.py": (
            GENERATED
            + "from typing import List\n"
            + "from gsuid_core.utils.database.models import GsBind, GsUser\n"
            + "from gsuid_core.utils.error_reply import UID_HINT\n"
            + "from .add_ck import refresh_ck_by_uid_list\n"
            + refresh["get_ck_by_stoken"]
            + "\n\n"
            + refresh["get_ck_by_all_stoken"]
            + "\n"
        ).encode("utf-8"),
        "plugin_cookie_manager/_native_cookie_format.py": _render(
            "from typing import Dict\nfrom .add_ck import serialize_cookie", [formatter]
        ),
        "plugin_cookie_manager/_native_input.py": (
            GENERATED
            + """from http.cookies import SimpleCookie
from typing import Dict, List, Optional
from gsuid_core.utils.database.utils import SERVER, SR_SERVER, ZZZ_SERVER
from gsuid_core.utils.database.models import GsUser, GsUID, GsCache
from gsuid_core.utils.error_reply import UID_HINT
from gsuid_core.utils.cookie_manager.add_ck import (
    build_cn_account_cookie, get_all_bind_uid, is_overseas_account, get_persist_cookie_data,
    get_account_id, get_cookie_value, serialize_cookie, sk_list, ck_list, lt_list, mid_list,
)
from plugin_account_intake import intake_issuer as mys_api
"""
            + f"PUBLIC_ERRORS = frozenset({literal_errors!r}) | {{UID_HINT}}\n\n"
            + original
        ).encode("utf-8"),
        "native_account_services/core_command/__init__.py": _render("", plugin.body),
        "native_account_services/core_command/user_login.py": _render(
            """import json
from typing import Dict
from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.models import Event
from gsuid_core.message_models import Button
from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
""",
            [*services, *handlers, *registrations],
        ),
    }
