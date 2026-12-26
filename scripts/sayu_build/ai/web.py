"""Package the pinned search providers without granting outbound transport."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


_PROVIDERS = {
    "anysearch": "97e709229ac60d8b95cebb865710f5809edba7262912f2337f35704bfdf90304",
    "deepseek": "1503f504ffdc1d8c8e00aa9716157f35d0629787ce06baf539c469996165880c",
    "exa": "e920f86fe8f0413029748d2953a42fd66eea1458b93034cbab30a3bf620c86fb",
    "firecrawl": "18770846a7a384ef80f9f4d36a96cfc393d58ad15ae8d2677e5f9c831aaf010a",
    "jina": "2e224203d038096a8ba63854f1a9c73e490c863324945f064f89dc9cf2767534",
    "keenable": "3541bbcc79f174adb58260bd29a65660c8aecf9a75420a344be40873c1c77a79",
    "parallel": "725ad6d327a466d05accd39c096a0e6bcf28d687a21bdbd5cdc347527c9b0b9d",
    "specstream": "4651373c487220a570cfce2db130edd5a6916fdc8a1fea9b2d0ceaae7a40c395",
    "tavily": "1091bf88aef1b3e8cc445dbd972e9a4f7c51fb8b1ae78dd1b52d09184f86ac17",
    "tinyfish": "5267068e5068a59218fff148a7fe0cf4c31734354d95dde74508d05545518349",
}


def _source(path, digest):
    return verified_source(REFERENCE, "gsuid_core/ai_core/" + path, digest, commit=COMMIT)


def _parallel(raw, declarations):
    # Keep the native tool arguments, strict schemas and response handling.
    # Only the remote RPC needs the MCP and FastMCP client stacks.
    tree = ast.parse(declarations(raw, """
import re
from typing import TypedDict
from pydantic import BaseModel, ValidationError
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.mcp.utils import sanitize_mcp_text
from ..web_http import is_source_url, truncate_markdown
from .date_utils import normalize_published_date
""", """
_PARALLEL_MCP_URL _BOUNDARY_TAG_RE _ParallelHit _ParallelResponse _ParallelExtractHit
_ParallelExtractError _ParallelExtractResponse ParallelSearchResult _clean_result_text
_call_parallel_mcp parallel_search _extract_fetch_markdown parallel_fetch_markdown
"""))
    rpc, = (n for n in tree.body if getattr(n, "name", "") == "_call_parallel_mcp")
    rpc.returns = None
    rpc.body = ast.parse("raise _Unsupported('external search requires host authority')").body
    return tree


def _http(raw, *, shared):
    # Keep timeout and error classification independent of client creation.
    # httpx2 is optional in minimal workers.
    if not shared:
        raw = raw.replace(b"import aiohttp", b"import aiohttp\nfrom .. import web_http as _http")
        raw = raw.replace(b"import httpx2", b"from .. import web_http as _http")
        return ast.parse(raw.replace(b"httpx2.HTTPError,", b"*_http._http_errors,")
                         .replace(b"httpx2.Timeout(", b"_http._timeout(")
                         .replace(b"httpx2.AsyncClient(", b"_http._http_client(")
                         .replace(b"aiohttp.ClientSession(", b"_http._aio_session("))
    imports = b"""from importlib.util import find_spec
if find_spec('httpx2') is not None:
    from httpx2 import HTTPError, Timeout as _timeout
    _http_errors = (HTTPError,)
else:
    _http_errors = ()
    _timeout = float

def _http_client(**kwargs):
    raise _Unsupported('web requests require host authority')

def _aio_session(**kwargs):
    raise _Unsupported('web requests require host authority')
"""
    return ast.parse(raw.replace(b"import httpx2", imports)
                     .replace(b"httpx2.HTTPError,", b"*_http_errors,")
                     .replace(b"httpx2.Timeout(", b"_timeout(")
                     .replace(b"httpx2.AsyncClient(", b"_http_client("))


def add_web_api(files, declarations, guarded):
    modules = {
        "web_http.py": "f7cfbccafeda71093427eb33dcc148d3fe66e8d553efa5780d281714f83e5323",
        "web_search/search.py": "86a9f276f7a3b0c281f7a71bdf0d6eb28c0b7e369de39f4c5019bdc963dcbb99",
        **{f"web_search/{provider}_search.py": digest for provider, digest in _PROVIDERS.items()},
    }
    for path, digest in modules.items():
        raw = _source(path, digest)
        if path == "web_search/parallel_search.py":
            tree = _parallel(raw, declarations)
        else:
            tree = _http(raw, shared=path == "web_http.py")
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("_"):
                index = int(ast.get_docstring(node) is not None)
                node.body[index:index] = ast.parse("_check_active()").body
        # Unsupported derives from ValueError. Never classify a revoked grant
        # as a retryable failure, including callbacks with broad retry_errors.
        for node in ast.walk(tree):
            if isinstance(node, ast.Try) and node.handlers:
                node.handlers.insert(0, ast.ExceptHandler(type=ast.Name("_Unsupported"), body=[ast.Raise()]))
        code = guarded(ast.unparse(tree), path)
        compile(code, path, "exec")
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files["plugin_ai_resources/" + path] = notice.encode() + code
