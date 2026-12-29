"""Package the public game API namespaces and the host-bound Hakush reader."""

import ast

from sayu_build.reference import REFERENCE, verified_source
from sayu_build.syntax import definition


def verified_public_apis(reference=REFERENCE):
    # Keep the pinned lazy exports, type declarations and endpoint constants.
    # Requests still run through the worker's host-bound transports.
    files = {}
    for name, expected in (
        ("types.py", "d6e9bb59bf51375e3ab3e57c7ca3c7e81adb36df052834fbc493ae582144df5f"),
        ("akashadata/__init__.py", "5d84383016c84a4eb8a6288b8d29c2b72d47b0b002058a6b82ead0a742e02130"),
        ("akashadata/api.py", "13091c21f7e046d308238b9503730cf87a06b31d7d63f9e251e637d5513beda4"),
        ("akashadata/models.py", "a83698631ca11aa320dc0666e207011b6b8121d2260ec11f4eb57ae72840ab3e"),
        ("ambr/__init__.py", "eadbb4ae9aa9dce6b6179f7758dbdb3bf9224f686e3984762448f7d351f35d1a"),
        ("ambr/api.py", "715656aa4aefd08b5a56bcd39e4d14fe585c5b245ef49748d03e6cfabfd05a25"),
        ("ambr/models.py", "6abc6c4933c979e675a56ecdd66d12215f9c3cffa2b2b64e0c37acf73e809f5f"),
        ("enka/__init__.py", "50cace0c0104d1c31b0332ce8c81df71d5cfd0ac0ceaf22b4228443aed4ee527"),
        ("enka/models.py", "5c42afc90c1d7cd04ddfc79524528cef21ffd5d021b952a34aa33487489d643c"),
        ("hakush/__init__.py", "14d574b9023c227a3ac662f85c3f76bf6c38635ee0c0e00afaf3837fd9b32d8b"),
        ("hakush/api.py", "dde5ddf44005573f02348ac23133c4636335fdf2ab0174b164fe6f708e5988a9"),
        ("hakush/models.py", "3e0424293c9c6132a258bc9100819e40eee82e31e1656be39e56732d023b6ac8"),
        ("hakush/request.py", "09bed65c56113e35468500371f3d73375747c1a7770cec1c552734bdc577668e"),
        ("hhw/__init__.py", "f4139f531beb848bb8aeb30226f3e2e7fb90508d742ab327053daf47b987f024"),
        ("minigg/__init__.py", "88c4653c15096639f69f7a9f5a47dd80546badf847b7fff93ed15bfe3ff350b0"),
        ("mys/__init__.py", "faa7b879a2db9185e522003a7eff99b3b0a55d5b43ea48dd94cc782ca7644b1c"),
    ):
        raw = verified_source(reference, "gsuid_core/utils/api/" + name, expected)
        if name == "hakush/request.py":
            tree = ast.parse(raw)
            request = definition(tree, "_hakush_request")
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
