"""Build the pinned skill parser, private catalogue and administration tools."""

import ast

from sayu_build.ai import compile_ai, declarations, read_ai
from sayu_build.ai.guards import guarded
from sayu_build.syntax import definition, prepend, propagate_unsupported, unsupported


DIGESTS = {
    "skills/loader.py": "048e5762a683cce1933ebe27546c1c631a573bbbb200ba046736ba856b2ff14a",
    "skills/operations.py": "a4fdccc0344aa8727c9244a89c4abbe24947f86a7ed997758f1a52d272321489",
    "skills/resource.py": "b3c25042f7c8e54c8661c664e9cd176389102f5f64d45378e6d49b5a52d8f81f",
    "skills/__init__.py": "a174c40f790b595fc31ebe76eae3f2df25828353b0e931bc9e1c9c088d12eed2",
    "buildin_tools/skill_tools.py": "e35ced7283df47ef00c3a3d4e9f619fbb2463dfe09e86abfdc3bed143058dfe6",
    "buildin_tools/skill_installer.py": "85acf029931a20c31f21fda2747d32a8eafd80402e40724ecf78bbe00dfc13ec",
}


def _operations(data):
    tree = ast.parse(declarations(data, """
import json
import re
from pathlib import Path
from typing import List, Tuple, Optional, TypedDict, NotRequired
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from .loader import Skill, load_skills_from_directories
from .resource import (
    SKILLS_PATH, CORE_SKILL_PLUGIN, SKILLS_STATE_PATH, skills, disabled_skills,
    plugin_skill_dirs, skill_source_plugin,
)
""", """
_BUILTIN_CORE_SKILL_NAMES _rebuild_source_map _rebuild_skills SkillToggleResult
is_plugin_skill get_skill_source readonly_skill_message is_skill_enabled get_enabled_skills
save_disabled_skills set_skill_enabled register_builtin_core_skills register_plugin_skill_directory
unregister_plugin_skill_directories
delete_skill SkillInstallResult _safe_name install_skill update_skill_markdown get_skill_markdown_path
"""))
    by_name = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    # Preserve native validation and read-only diagnostics before touching the filesystem.
    for name, method in (("update_skill_markdown", "update(skill_name, content)"),
                         ("delete_skill", "remove(skill_name)")):
        fn = by_name[name]
        path = next(n for n in fn.body if isinstance(n, ast.Assign))
        path.value = ast.parse("_files.editable(skill_name)", mode="eval").body
        op = next(n for n in fn.body if isinstance(n, ast.Try))
        op.body[0] = ast.parse(f"_files.{method}").body[0]
        propagate_unsupported(op)
    save = by_name["save_disabled_skills"]
    payload = next(n for n in save.body if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "payload")
    save.body[1:] = [payload, ast.parse("_files.save(state_path, payload)").body[0]]
    install = by_name["install_skill"]
    install.body[2:] = unsupported("network skill installation requires host authorization")
    # Workers contain no standalone core documentation tree. Never search
    # the archive's parent directories for a host's .agents/skills.
    by_name["register_builtin_core_skills"].body[1:] = ast.parse("return 0").body
    by_name["get_skill_markdown_path"].body.insert(3, ast.parse("_files.document(skill)").body[0])
    return tree


def _guard_files(tree):
    prepend(tree, "from gsuid_core.ai_core import skill_files as _files")
    rules = {
        "load_skill_from_dir": "_files.scan(skill_dir)",
        "load_skills_from_directories": "for folder in directories: _files.scan(folder)",
        "load_disabled_skills": "_files.state(state_path)",
        "set_skill_enabled": "_files.write()\n_files.state(state_path)",
        "register_plugin_skill_directory": "_files.plugin_directory(path, plugin)",
        "unregister_plugin_skill_directories": "_files.authorize_plugin(plugin)",
        "register_builtin_core_skills": (
            "if skills_root is not None: raise _Unsupported('cannot mount a second core skill source')"
        ),
        "_resolve_skill_file": "_files.assets(skill)",
    }
    for fn in tree.body:
        if getattr(fn, "name", None) in rules:
            prepend(fn, rules[fn.name])


def add_skill_api(files):
    for name in DIGESTS:
        data = read_ai(DIGESTS, name)
        if name == "skills/operations.py":
            tree = _operations(data)
        else:
            tree = ast.parse(data)
        if name.startswith("buildin_tools/"):
            if name == "buildin_tools/skill_installer.py":
                tree.body.insert(1, ast.parse("from __future__ import annotations").body[0])
            imports = next(n for n in tree.body if isinstance(n, ast.ImportFrom) and n.module == "pydantic_ai")
            idx = tree.body.index(imports)
            tree.body[idx:idx + 1] = ast.parse("""
try:
    from pydantic_ai import RunContext
except ModuleNotFoundError as exc:
    if exc.name != 'pydantic_ai':
        raise
""").body
        if name == "buildin_tools/skill_tools.py":
            fn = definition(tree, "run_skill_script")
            # The real tool still validates selection, permissions and script lookup.
            fn.body[6:] = unsupported("skill scripts require a host execution grant")
        _guard_files(tree)
        code = guarded(ast.unparse(tree), name)
        files["plugin_ai_resources/" + name] = compile_ai(name, code)
