"""Pin the native kit catalog and expose only executable worker hooks."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


DIGESTS = {
    "evidence": "bf40d05edd1420d7662a657c5eea7da1cbd5ab6b2599935ef80ead648c7a3d6a",
    "favorability": "cc0ca5ad01e21fad284fd70d906e0b70c9b8690667c1ce52fcff1ced6cde3fbd",
    "group_profile": "16e4ae25734e82685f7a9bae535745db588803898d5bead3816c53573c53942b",
    "identity": "4c5de74242e236b3fff7baa1a1c52b4a982cf067c96a8e7dd060447d752e6fc8",
    "inbox": "43f5b3d305a3bdfcf851a7d4e83ec0e74b1f85efd01bda4710b83fb17719b7be",
    "meme": "8a2b6fd1b21973fbd3b601b296f1dd038e6e86fd5e1d02e8a6d289da1e86625c",
    "memory": "8928105ae193639408177e1ac942cbbb9c763f3f80652798e11dc81203192691",
    "mood": "eff9007a4c6aa9dc31d98cdab5a523dba87b5e2bf4f39d0c07b74d3613568777",
    "planning_context": "b365355a74d54b2440e4ac941c48d88a744e8e9dc060949735a8ad1fb32ab857",
    "scaffold": "e1f1e951701ecf2857771aab9d2d4b6ac7801a3ccfeb9ebbbe7df4cfab626891",
    "self_cognition": "6056bdb1e6b3509f454f0342674055d249c1ea10600dff1b6079a49a972f1d5d",
    "statistics": "68b9a3650fac285e5db3b3b7f5d51eb10201ab9fbf7ce7e94047e90207d28208",
}

# Only complete kits may occupy a slot. Individual renderers from other
# kits still work on supplied values without scheduling any background job.
LOCAL_KITS = {
    "evidence", "group_profile", "identity", "inbox", "mood", "planning_context", "scaffold",
    "self_cognition", "statistics",
}
LOCAL_FUNCTIONS = {
    "favorability": {"inject", "settle", "load_view"},
    "memory": {
        "retrieve_query_for_search", "_speaker_surfaces_from_ctx", "format_retrieved_memory",
        "should_prefetch_memory", "relevant_preference_contexts", "cog_scope_from_ctx",
        "_speaker_name", "_observe_meta", "_image_urls", "_event_own_image_ids", "_compose_observed_text",
    },
}


def add_kit_api(files, declarations, guarded):
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
    for kit, digest in DIGESTS.items():
        name = f"kits/{kit}.py"
        source = verified_source(REFERENCE, "gsuid_core/ai_core/" + name, digest, commit=COMMIT)
        tree = ast.parse(source)
        # Preserve native signatures, KIT registration, slot metadata and
        # decorators. Refuse incomplete kits before any of their hooks attach.
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            offset = int(ast.get_docstring(node) is not None)
            if kit not in LOCAL_KITS and node.name not in LOCAL_FUNCTIONS.get(kit, ()):
                reason = f"{name}:{node.name} requires a host AI backend"
                node.body[offset:] = ast.parse(f"raise _Unsupported({reason!r})").body
            elif node not in tree.body or node.name.startswith("_"):
                node.body[offset:offset] = ast.parse("_check_active()").body
        data = guarded(ast.unparse(tree).encode(), name)
        compile(data, name, "exec")
        files["plugin_ai_resources/" + name] = notice.encode() + data
