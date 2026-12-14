"""Seal the public HTML renderer, templates and rewrites without a browser or HTTP client."""

import ast

from current_reference import COMMIT, REFERENCE
from sign_assets import verified_source

DIGESTS = {
    "__init__.py": "6471cb0a2cc5e596b921983f220fdd0b4183b55ae99656042719d2ed1f3efa97",
    "im_templates.py": "dabc8d342114357a859c5d3c7611cc0e2d30ebe28fd4b9ae397aedbf856b2915",
    "mermaid_ink.py": "17a838a39c3e39027b5d4a7321aee4146347066310d3c16ee5a4f1384ef21ea2",
    "svg_chart_rewrite.py": "973071a9ef769cc5700073688661c15fa912f9ff361733ec78a72e8ebfb41660",
    "table_rewrite.py": "7356406fe70b0430ea0e0ae138018061a336ae6fcfe12eaabfc5aea5287bf2ee",
}


def _adapt(name, data):
    tree = ast.parse(data)
    imports = ast.parse("from gsuid_core import _render_scope\nfrom port_errors import Unsupported")
    start = next(i for i, node in enumerate(tree.body)
                 if isinstance(node, ast.ImportFrom) and node.module == "__future__")
    tree.body[start + 1:start + 1] = imports.body
    for node in tree.body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "_FONTS_DIR":
            node.value = ast.parse("_FONT_PATH.parent", mode="eval").body
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name in {"fetch_mermaid_svg", "expand_mermaid_in_html"}:
            # Do not let the native per-block error handler turn denied network
            # access into an image that looks like a successful delivery.
            code = "raise Unsupported('Mermaid diagrams require a host HTTP transport')"
            if node.name == "expand_mermaid_in_html":
                code = "if not _find_blocks(html): return html\n" + code
            node.body = ast.parse(code).body
        if not node.name.startswith("_"):
            offset = int(ast.get_docstring(node) is not None)
            node.body.insert(offset, ast.parse("_render_scope.check()").body[0])
        for call in ast.walk(node):
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                    and call.func.id == "Path" and len(call.args) == 1
                    and getattr(call.args[0], "id", "") in {"font", "md_path", "css_path"}):
                call.func = ast.parse("_render_scope.file", mode="eval").body
    result = ast.unparse(tree)
    compile(result, name, "exec")
    return result.encode("utf8")


def verified_html():
    files = {}
    for name, digest in DIGESTS.items():
        data = verified_source(REFERENCE, "gsuid_core/utils/html_render/" + name, digest, commit=COMMIT)
        if name in ("__init__.py", "mermaid_ink.py"):
            data = _adapt(name, data)
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files["plugin_utils/html_render/" + name] = notice.encode() + data
    return files
