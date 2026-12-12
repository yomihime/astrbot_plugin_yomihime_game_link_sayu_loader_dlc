"""Compare the projected result and its cookie serialization with pinned native code."""

import argparse
import ast
from hashlib import sha1, sha256
from http.cookies import SimpleCookie
from itertools import product
import json
from pathlib import Path
import sys
from typing import Any, Dict

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "worker"))


def pinned_tree(path, blob):
    data = path.read_bytes()
    assert sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest() == blob
    return ast.parse(data)


def reference_projection(root):
    path = root / "gsuid_core/utils/api/mys/account_request.py"
    tree = pinned_tree(path, "0d2e6bced22d6afa2c4645977043af1d041f0fb9")
    cls, = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "AccountMysApi"]
    method, = [node for node in cls.body if isinstance(node, ast.AsyncFunctionDef)
               and node.name == "get_all_token_by_stoken_os"]
    boundary, = [i for i, node in enumerate(method.body)
                 if isinstance(node, ast.Assign) and isinstance(node.value, ast.Await)]
    # Execute only the original statements following the issuer response.
    function = ast.parse("def project(mys_id, stoken, data): pass").body[0]
    function.body = method.body[boundary + 1:]
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {"Any": Any, "Dict": Dict}
    exec(compile(module, str(path), "exec"), namespace)
    return namespace["project"]


def native_cookie_serializer(root):
    path = root / "gsuid_core/utils/cookie_manager/add_ck.py"
    tree = pinned_tree(path, "3bb7a0496dbcebc8c63fd0939f5ea65876f9d4ee")
    keys = {"id_list", "sk_list", "ck_list", "mid_list", "persist_cookie_keys"}
    helpers = {"get_persist_cookie_data", "serialize_cookie"}
    selected = [node for node in tree.body if (
        isinstance(node, ast.Assign) and any(isinstance(dest, ast.Name) and dest.id in keys for dest in node.targets)
    ) or (isinstance(node, ast.FunctionDef) and node.name in helpers)]
    assert len(selected) == len(keys) + len(helpers)
    namespace = {"SimpleCookie": SimpleCookie, "Dict": Dict}
    exec(compile(ast.Module(selected, []), str(path), "exec"), namespace)
    return namespace["get_persist_cookie_data"], namespace["serialize_cookie"]


def compare(root):
    from plugin_account_projection import project_os_account_tokens

    native = reference_projection(root)
    initial_fields, serialize = native_cookie_serializer(root)
    account = "00017"
    current = "ygls1_" + "a" * 64
    session_ref = "ygls1_" + "b" * 64
    login_ref = "ygll1_" + "c" * 64
    cookie_ref = "yglc1_" + "d" * 64
    inputs = (
        (current, f"account_id={account};stoken={current};ignored=value"),
        ("v2_" + current, f"account_id_v2={account};stoken_v2=v2_{current};mid=prior-test-alias"),
        (current, f"login_uid={account};login_ticket=local-test-ticket"),
    )
    success = missing = 0
    ledger = sha256()
    for (submitted, message), session, login, cookie, mid in product(
        inputs,
        (None, session_ref, "v2_" + session_ref),
        (None, login_ref, "v2_" + login_ref),
        (None, cookie_ref, "v2_" + cookie_ref),
        (None, "test-account-alias"),
    ):
        issued = [(1, session), (2, login), (4, cookie)]
        tokens = [{"token_type": kind, "token": value} for kind, value in issued if value]
        wire = {"data": {"tokens": tokens, "user_info": {"mid": mid}}}
        expected = native(account, submitted, wire)
        actual = project_os_account_tokens(account, submitted, session=session, ltoken=login,
                                           cookie_token=cookie, mid=mid)
        assert type(actual) is type(expected) and actual == expected
        if expected == -999:
            missing += 1
        else:
            outputs = []
            for result in (expected, actual):
                fields = initial_fields(SimpleCookie(message))
                fields.update(result["cookies"])
                outputs.append(serialize(fields))
            assert outputs[0] == outputs[1]
            ledger.update(outputs[0].encode() + b"\0")
            success += 1
    assert (success, missing) == (108, 54)
    return {"source": "96cd7353be3100ff982bccc33e554961837c778e",
            "native_success_and_serialization": success, "native_missing_cookie": missing,
            "synthetic_serialization_ledger_sha256": ledger.hexdigest()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, default=ROOT / ".sayu-local/reference")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(json.dumps(compare(args.reference), indent=2), "utf8")
