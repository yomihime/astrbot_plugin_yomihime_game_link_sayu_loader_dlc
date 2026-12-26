"""Build native local persona operations without installers or host skills."""

import ast

DIGESTS = {
    "persona/placeholder_preview.py": "a4b2c76c1611119b373533812c7c9382b123a7b35a7622f94821016041111501",
    "persona/__init__.py": "27a8a37106e448a5e32e3d7b3d0c2412ccc6ed5e0f3cab2e01e0fe440af87eed",
    "persona/startup.py": "a3f74d46d800381da466184645a2a38e29186a5c1aec5a0bfa5a4cc2bc9744fe",
    "persona/persona.py": "8def8d6382851ff93c99e72728c32597d4c6e37ffa5acec08594c2693d4d1a94",
    "persona/config.py": "229a35e2730492d24bd3aad0f509c2d676317eabc9b42302fd0d99cb532d6840",
    "persona/config_rules.py": "6032c10cc919f488e54c8de81901d37e128a63662330ee37017447747fd4fc65",
    "persona/processor.py": "cfb38d562fdc9822d4ed0e2304ac0b9b4d918eaf3e01225e5c1651b357a5cdfa",
    "persona/mood.py": "f5640b931881e7d953b58e2fdffaf714d8ad4a1bee6b3274827484027d38dfe5",
    "persona/appearance.py": "e271d67e4f9faed60dfb0a053b4350f6e2951668d8248a2269655940cfe0439e",
    "persona/chat_style.py": "5d871e9f91f46d2ed371dfbabcdd796c34a9afd408cd5655cfcb55ff4b32a0e7",
    "persona/meme_style.py": "a3a68eba3522c8c035c4ee7202691775449bcd4a9a0b0d2237f1b6c2678f966e",
    "persona/prompts.py": "07825b0a289007699633eb34e0357b4bef44c2c656513246735228ac8f8c03ca",
    "meme/vocab.py": "a2720e646473b35bf1bac0f6ead13bdcc3c8a7eac944bf9d58c1fa13054fff31",
    "persona/store.py": "f3ea972c772849845156ddae5287d0c6d3b60181e4a12885e77217251a91b9c7",
    "persona/bundle.py": "f44f862205144a87a7d4789621b2b0f666ea9af95dd5621faa80c9c260aad206",
    "prompt_group/store.py": "f6396985345c98363940cd0e3554b5c407da423582e230a4c16f9b8be25cdaa2",
}

def _method(tree, name):
    return next(n for n in ast.walk(tree) if getattr(n, "name", "") == name)


def _methods(tree, cls):
    return [f for f in _method(tree, cls).body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _persona(data):
    tree = ast.parse(data)
    tree.body = [node for node in tree.body if not isinstance(node, ast.Import)]
    tree.body[:0] = ast.parse("""
from plugin_ai.persona import checked, directory, private_root, store, delete_profile
from .models import SUPPORTED_AUDIO_FORMATS
""").body
    for fn in _methods(tree, "Persona"):
        if fn.name == "__init__":
            fn.body = ast.parse("self.name = name\nself._files = PersonaFiles(directory(name))").body
        elif fn.name == "load_content":
            fn.body[-1:] = ast.parse("return checked(self._files.markdown_path).read_text(encoding='utf8')").body
        elif fn.name == "save_content":
            fn.body = ast.parse("store(self._files.markdown_path, content.encode('utf8'))").body
        elif fn.name in ("save_avatar", "save_image"):
            attr = fn.name[5:] + "_path"
            fn.body = ast.parse(f"path = self._files.{attr}\nstore(path, image_data)\nreturn str(path.absolute())").body
        elif fn.name == "save_audio":
            fn.body = ast.parse("""
if not extension.startswith("."):
    extension = "." + extension
if extension not in SUPPORTED_AUDIO_FORMATS:
    raise ValueError("unsupported audio extension")
path = self._files._get_audio_path_with_extension(extension)
store(path, audio_data)
return str(path.absolute())
""").body
        elif fn.name == "delete":
            fn.body = ast.parse("return delete_profile(self.name)").body
        if fn.name == "list_all":
            fn.body[:0] = ast.parse("private_root()").body
        fn.body[:0] = ast.parse("_check_active()").body
    return ast.unparse(tree).encode()


def _models(data):
    tree = ast.parse(data)
    tree.body[:0] = ast.parse("from plugin_ai.persona import checked").body
    for fn in _methods(tree, "PersonaFiles"):
        if fn.name in {"markdown_path", "avatar_path", "image_path", "_get_audio_path_with_extension"}:
            ret = fn.body[-1]
            ret.value = ast.Call(func=ast.Name(id="checked"), args=[ret.value], keywords=[])
        fn.body[:0] = ast.parse("_check_active()").body
    return ast.unparse(tree).encode()


def _config(data, settings):
    tree = ast.parse(data)
    cls = "PersonaSettingsManager" if settings else "PersonaConfigManager"
    tree.body = [node for node in tree.body if getattr(node, "module", "") != "boltons.fileutils"]
    tree.body[:0] = ast.parse("""
from plugin_ai.persona import checked, directory, private_root, store as _store
from plugin_settings import _check_write
""").body
    if not settings:
        # Keep legacy channel conversion, failure retries and rollback. Only
        # the final write goes through the private atomic file publisher.
        migrate = _method(tree, "_migrate_legacy_scope_file")
        migrate.body[:0] = ast.parse("config_path = checked(config_path)").body
        attempt = next(n for n in migrate.body if isinstance(n, ast.For))
        retry = next(n for n in attempt.body if isinstance(n, ast.Try))
        assert isinstance(retry.body[0], ast.With)
        retry.body = ast.parse("_store(config_path, payload)\nlast_err = None\nbreak").body
    for method in _methods(tree, cls):
        if method.name.startswith(("set_", "delete_", "restore_", "assign_", "apply_")):
            method.body.insert(int(ast.get_docstring(method) is not None), ast.parse("_check_write()").body[0])
        if method.name == "get_persona_for_session":
            # Public routing reads channel deployment. Only a matching
            # private delivery can additionally select its own DM lease.
            method.body.insert(int(ast.get_docstring(method) is not None), ast.parse(
                "from plugin_ai.proactive import has_private_preferences"
            ).body[0])
            for branch in method.body[:]:
                if not isinstance(branch, ast.If):
                    continue
                if "HTTP_AGENT" in ast.unparse(branch.test):
                    branch.body = ast.parse("raise _Unsupported('HTTP persona overrides require a host')").body
                elif ast.unparse(branch.test) == "is_private_chat and user_id":
                    branch.test = ast.parse(
                        "is_private_chat and user_id and has_private_preferences(user_id, parts[1])", mode="eval"
                    ).body
        if method.name == "_get_config_path":
            filename = "persona.json" if settings else "config.json"
            method.body = ast.parse(f"return checked(directory(config_name) / {filename!r})").body
        if method.name in ("get_all_configs", "_list_configs", "__init__"):
            method.body[:0] = ast.parse("private_root()").body
        method.body[:0] = ast.parse("_check_active()").body
    if settings:
        fn = _method(tree, "get_persona_setting")
        fn.body[:0] = ast.parse("""
if persona_name and is_safe_filename(persona_name) and directory(persona_name).exists():
    from plugin_ai.persona import existing
    existing(persona_name)
""").body
    for statement in ast.walk(tree):
        if isinstance(statement, ast.Try) and statement.handlers:
            # Unsupported derives from ValueError. An unavailable HTTP
            # override or unsafe file must not select a fallback persona.
            statement.handlers[:0] = [ast.ExceptHandler(type=ast.Name("_Unsupported", ast.Load()), body=[ast.Raise()])]
    return ast.unparse(tree).encode()


def resource(data, declarations):
    result = declarations(data, """from __future__ import annotations
import re, json
from typing import Tuple, Optional
from pathlib import Path
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from .persona import Persona
from plugin_ai.persona import checked, directory, store
from plugin_ai.persona_io import manage, copy_profile, voice_file
""", """
_STYLE_BLOCK_RE _STYLE_INLINE_RE _TONE_BLOCK_RE _TONE_INLINE_RE _IDENTITY_RE
_TONE_SKIP_LINE_PREFIXES _TONE_SKIP_TOKENS _TONE_SPLIT_RE _TONE_PUNCT_ONLY_RE
_TONE_TRAIL_PUNCT _NAME_RE _INTEREST_RE _PRESENCE_TOPIC_RE _PRESENCE_EXAMPLE_RE
_META_LINE_PREFIXES _pick_concrete_line extract_tone_markers reply_ends_with_tone_marker
extract_compact_persona allocate_copy_name save_persona load_persona list_available_personas
get_persona_avatar_path get_persona_image_path get_persona_audio_path get_persona_metadata
_voice_anchor_cache _tone_marker_cache invalidate_voice_anchor_cache
_TRIGGER_CLAUSE_RE _strip_trigger_clauses _extract_voice_anchor_from_persona _VOICE_ANCHOR_FILENAME
get_voice_anchor get_tone_markers migrate_voice_anchor_from_config _write_json_atomic
_load_voice_anchor_from_disk copy_persona delete_persona
""")
    tree = ast.parse(result)
    _method(tree, "_write_json_atomic").body = ast.parse(
        "store(path, json.dumps(data, indent=4, ensure_ascii=False).encode('utf8'))"
    ).body
    for name in ("get_voice_anchor", "get_tone_markers", "migrate_voice_anchor_from_config",
                 "_load_voice_anchor_from_disk"):
        method = _method(tree, name)
        method.body[1:1] = ast.parse("if persona_name: directory(persona_name)").body
        for call in ast.walk(method):
            if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "open":
                call.func.id = "voice_file"
            if isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "exists":
                call.func.value = ast.Call(ast.Name("checked", ast.Load()), [call.func.value], [])
    # Copy only known profile files. Managed marketplace sources, links and
    # unexpected content are rejected before anything is written.
    copy = _method(tree, "copy_persona")
    copy.body[1:1] = ast.parse("manage(source_name)").body
    first = next(i for i, node in enumerate(copy.body)
                 if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "dest_dir")
    last = next(i for i, node in enumerate(copy.body)
                if isinstance(node, ast.ImportFrom) and node.module == "gsuid_core.ai_core.meme.pack_model")
    copy.body[first:last] = ast.parse(
        "copy_profile(source_name, dest_name, persona_config_manager, EMPTY_CHANNEL_DEPLOYMENT)"
    ).body
    reset, = [n for n in copy.body if isinstance(n, ast.If) and "restore_channel_deployment" in ast.unparse(n.test)]
    copy.body.remove(reset)
    copy.body = [n for n in copy.body if not isinstance(n, ast.Import)
                 and not (isinstance(n, ast.ImportFrom) and n.module == "gsuid_core.utils.path_safety")]
    delete = _method(tree, "delete_persona")
    delete.body[1:1] = ast.parse("manage(char_name)").body
    attempt = next(n for n in delete.body if isinstance(n, ast.Try))
    attempt.body[:1] = ast.parse("persona_config_manager.drop_cache(char_name)").body
    save = _method(tree, "save_persona")
    # Authorize both stores before the first write. Rewrites of an existing
    # Markdown card do not touch the private default-pack table.
    persist = next(i for i, stmt in enumerate(save.body) if isinstance(stmt, ast.Expr)
                   and isinstance(stmt.value, ast.Await))
    save.body[persist:persist] = ast.parse("""
if not existed:
    from plugin_ai.store import owner
    owner(write=True)
""").body
    fn = _method(tree, "get_persona_metadata")
    fn.body[-5:] = ast.parse("""
if checked(persona.dir_path / "persona_store.json").exists():
    raise _Unsupported("managed persona installations require a host")
data["managed"] = False
return data
""").body
    return ast.unparse(tree).encode()


def _source_metadata(data, declarations):
    """Only the private source marker is mutable. Git and installers stay outside the worker."""
    tree = ast.parse(declarations(data, """
import json
from pathlib import Path
from typing import Optional, TypedDict
from gsuid_core.utils.path_safety import is_safe_filename
from plugin_ai.persona import directory, checked, private_root, store
from plugin_ai import persona_bundle as _bundle
from plugin_settings import _check_write

def __getattr__(name):
    if name == "PERSONA_REPO_PATH":
        return _bundle.repos()
    raise AttributeError(name)
""", """
SOURCE_MARKER PERSONA_STORE_LIB LOCAL_OVERRIDE_KEYS PersonaSource _source_path read_source
is_git_managed write_source drop_source installed_git_personas is_repo_pack find_bundle_root
"""))
    _method(tree, "find_bundle_root").body[1:1] = ast.parse("""
from .bundle import BundleError
repo_dir = _bundle.inspect_tree(repo_dir)
""").body
    _method(tree, "_source_path").body = ast.parse(
        "return checked(directory(persona_name) / SOURCE_MARKER)"
    ).body
    _method(tree, "write_source").body = ast.parse(
        "store(_source_path(persona_name), json.dumps(source, ensure_ascii=False, indent=2).encode('utf8'))"
    ).body
    _method(tree, "drop_source").body[:0] = ast.parse("_check_write()").body
    _method(tree, "installed_git_personas").body[:0] = ast.parse("private_root()").body
    for stmt in ast.walk(tree):
        if isinstance(stmt, ast.Try):
            stmt.handlers[:0] = [ast.ExceptHandler(type=ast.Name("_Unsupported"), body=[ast.Raise()])]
    return ast.unparse(tree).encode()


def _appearance(data):
    """Retain native local matching, including reference photos and cache invalidation."""
    tree = ast.parse(data)
    tree.body.extend(ast.parse(
        "from plugin_ai.persona import checked, directory, portrait_directory, private_root"
    ).body)
    _method(tree, "appearance_path").body = ast.parse(
        "return checked(directory(persona_name) / 'appearance.txt')"
    ).body
    _method(tree, "_persona_dir").body = ast.parse(
        "return portrait_directory(persona_name, _CANONICAL_STEMS, _IMAGE_EXTS, _SELF_REFS_DIR)"
    ).body
    refresh = _method(tree, "refresh_appearance_card")
    start = next(i for i, node in enumerate(refresh.body)
                 if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "prompt")
    refresh.body[start:] = ast.parse(
        "raise _Unsupported('portrait analysis requires an authorized vision provider')"
    ).body
    _method(tree, "refresh_all_appearance_cards").body.insert(0, ast.parse("private_root()").body[0])
    return ast.unparse(tree).encode()


def build(name, data, declarations):
    if name == "persona/bundle.py":
        from sayu_build.ai.persona_bundle import build_bundle

        return build_bundle(data)
    if name == "persona/__init__.py":
        tree = ast.parse(data)
        _method(tree, "__getattr__").body[:0] = ast.parse("_check_active()").body
        return ast.unparse(tree).encode()
    if name == "persona/startup.py":
        tree = ast.parse(declarations(data, """from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.configs.ai_config import ai_config
""", "init_default_personas"))
        init = _method(tree, "init_default_personas")
        off = next(i for i, n in enumerate(init.body) if isinstance(n, ast.If) and "ai_config" in ast.unparse(n.test))
        init.body[off + 1:] = ast.parse("raise _Unsupported('AI persona startup requires a host')").body
        return ast.unparse(tree).encode()
    if name == "persona/persona.py":
        return _persona(data)
    if name == "persona/models.py":
        return _models(data)
    if name == "persona/placeholder_preview.py":
        return data.replace(b"from pytz import timezone", b"from zoneinfo import ZoneInfo as timezone")
    if name in ("persona/config.py", "persona/settings.py"):
        return _config(data, name == "persona/settings.py")
    if name == "persona/resource.py":
        return resource(data, declarations)
    if name == "persona/appearance.py":
        return _appearance(data)
    if name == "persona/mood.py":
        from sayu_build.ai.conversation import _private_tables

        return _private_tables(data, {"_mood_states"})
    if name == "persona/prompts.py":
        return declarations(data, "", """ROLE_PLAYING_START SYSTEM_CONSTRAINTS TOOL_ORCHESTRATION_CONSTRAINTS
INNER_OS_MARKER CHARACTER_BUILDING_TEMPLATE""")
    if name == "prompt_group/store.py":
        from sayu_build.ai.journal_prompts import store

        return store(data)
    if name == "persona/store.py":
        return _source_metadata(data, declarations)
    return data
