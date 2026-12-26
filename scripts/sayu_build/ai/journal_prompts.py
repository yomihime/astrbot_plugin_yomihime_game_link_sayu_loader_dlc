"""Ship the prompt catalogue without importing its background executors."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


_TEMPLATES = {
    "heartbeat.decision": (
        "f9799be3777efbf42ceb594611a9fa7d74baf3294ef6bf1c9e6030365504aaca",
        "DECISION_USER_TEMPLATE PROACTIVE_MESSAGE_USER_TEMPLATE",
    ),
    "scheduled_task.executor": (
        "0e6c7644fd04da1811a61523ea0c631df5ac614814df6e0fd3334be8adba3c86",
        "SCHEDULED_TASK_EXECUTOR_PROMPT",
    ),
    "autonomy.runner": (
        "a7e02f5cfc803c4091e64af13d88c99fad99aad88d8dcebc0620833574aa2f9d",
        "AUTONOMY_SYSTEM_GUIDE",
    ),
    "proactive.speak": (
        "79df10607306b9ec23087cbbd19018f2e0f56d8c5274e716f115eb1a0749f413",
        "AUTONOMY_SPEAK_USER_TEMPLATE",
    ),
}


def templates(module):
    digest, names = _TEMPLATES[module]
    name = "gsuid_core/ai_core/" + module.replace(".", "/") + ".py"
    source = verified_source(REFERENCE, name, digest, commit=COMMIT)
    return {n.targets[0].id: ast.literal_eval(n.value) for n in ast.parse(source).body
            if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", None) in names.split()}


class _StaticTemplates(ast.NodeTransformer):
    def visit_ImportFrom(self, node):
        module = (node.module or "").removeprefix("gsuid_core.ai_core.")
        if module not in _TEMPLATES:
            return node
        values = templates(module)
        return [ast.Assign([ast.Name(name.name, ast.Store())], ast.Constant(values[name.name]), lineno=node.lineno)
                for name in node.names]


def catalog(data):
    return ast.unparse(_StaticTemplates().visit(ast.parse(data))).encode()


def store(data):
    tree = ast.parse(data)
    methods = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    pos = tree.body.index(methods["_file"])
    tree.body[pos:pos] = ast.parse("""
from plugin_ai.persona_io import prompt_root, prompt_path, write_prompt
from plugin_ai.persona import checked, directory
from plugin_settings import _check_write
""").body
    methods["_file"].body[-1:] = ast.parse("return prompt_path(name)").body
    methods["_write_text"].body = ast.parse("write_prompt(path, text)").body
    methods["delete_group"].body[:0] = ast.parse("_check_write()").body
    binding = methods["group_name_for_persona"]
    validate = next(n for n in binding.body if isinstance(n, ast.Try))
    validate.body = ast.parse("path = checked(directory(persona_name) / 'config.json')").body
    groups = methods["list_groups"]
    groups.body[:0] = ast.parse("prompt_root()").body
    for call in ast.walk(groups):
        if isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "is_file":
            call.func.value = ast.parse("prompt_path(child.name)", mode="eval").body
    return ast.unparse(tree).encode()
