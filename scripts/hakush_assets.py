"""Retain the fixed public Hakush reader and replace its HTTP boundary."""

import ast

from sign_assets import verified_source


def verified_hakush(reference):
    # zipimport requires an explicit directory entry for a namespace package.
    files = {"plugin_public_ports/hakush/": b""}
    for name, expected in (
        ("types.py", "d6e9bb59bf51375e3ab3e57c7ca3c7e81adb36df052834fbc493ae582144df5f"),
        ("hakush/api.py", "dde5ddf44005573f02348ac23133c4636335fdf2ab0174b164fe6f708e5988a9"),
        ("hakush/models.py", "3e0424293c9c6132a258bc9100819e40eee82e31e1656be39e56732d023b6ac8"),
        ("hakush/request.py", "09bed65c56113e35468500371f3d73375747c1a7770cec1c552734bdc577668e"),
    ):
        raw = verified_source(reference, "gsuid_core/utils/api/" + name, expected)
        if name == "hakush/request.py":
            tree = ast.parse(raw)
            request = next(node for node in tree.body if getattr(node, "name", None) == "_hakush_request")
            request.body = ast.parse("return await read_json(url, method, header, params, data)").body
            for node in tree.body:
                if isinstance(node, ast.ImportFrom) and node.module == "httpx2":
                    node.module = "plugin_hakush"
                    node.names = [ast.alias(name="read_json")]
                elif isinstance(node, ast.ImportFrom) and node.level == 2 and node.module == "utils":
                    node.level, node.module = 0, "plugin_public_api"
                    node.names = [ast.alias(name="HEADER", asname="_HEADER")]
            raw = (ast.unparse(tree) + "\n").encode("utf8")
        files["plugin_public_ports/" + name] = raw
    return files
