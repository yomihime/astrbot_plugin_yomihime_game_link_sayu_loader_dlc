"""Build local meme image operations, scoring and private SQL storage."""

import ast

from sayu_build.ai.media import MEME_CONFIG, OBSERVER
from sayu_build.ai.meme_store import storage
from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source

DIGESTS = {
    "config": MEME_CONFIG,
    "observer": OBSERVER,
    "pack_model": "a640645256ba5f1a7a24f9347c82b20077b3160b5a8eb5ca4c07ffc2eb7368c1",
    "pack_migrate": "2ef34bc4386438b16b60418d310224e104f0b11656b8b2d1e6e7221b6e93c7e1",
    "database_model": "25abb4f379aa95aedcabba900d0975935c304ee566371928e4bba072ba86988b",
    "normalize": "dd7d016f41783e5fe1b70372dfba3a74fe5d94943ad1163f743b3ee7d5dfcab1",
    "thumb": "42622bd439d2a4f1d831a52d54e44d5d36e99efe5edd9015aafe2202742bbad5",
    "filter": "930b3cd2c3ee54567ac4fca5ebd5fec03f88e4b3fe29bec49d4a70b8a0aa39f0",
    "library": "a90db4af523d78edb1ea43ee18b16d147f176f7dcb91e6e4125d46e3486b348f",
    "selector": "dc001ee5578c45ecbd0112b72ba3b97978a71133f06467e335120cfee04573b8",
    "store": "c952bb1ff801af28d074e98ffafab7fd815b2d6e8a0afc470e77e5df1930c731",
    "tagger": "31127bcfd63bcf17ebe6943b4139f2e4f03335623ba6b11e0f23a9c0a2c21e70",
}

_LOCAL = {
    "config": ("""from typing import Dict, List
from gsuid_core.utils.plugins_config.models import GSC, GsBoolConfig, GsFloatConfig
""", """MEME_ALLOWED_MIME MEME_DAILY_COLLECT_LIMIT MEME_TAG_INTERVAL_SEC MEME_RECENT_EXCLUDE_COUNT
MEME_PICK_CANDIDATE_COUNT MEME_MAX_FILE_KB MEME_MAX_EDGE MEME_MIN_WIDTH MEME_MIN_HEIGHT CONFIG_DEFAULT"""),
    "observer": ("from dataclasses import dataclass", "MemeCollectRecord"),
    "store": ("from typing import Literal, TypedDict", """AssetKind CatalogPackEntry InstalledMemePack
MemeStoreTagItem MemeStorePackDetail MemeStoreInstallResult MemeStoreUpdateResult MemeStoreUninstallResult
PackPersonasBindResult MemePackImportError"""),
    "tagger": ("""import re
from typing import Literal, Optional
from dataclasses import dataclass
""", """TagMode TagJob MemeTagResult _BANNED_GENERIC_EMOTIONS _NEGATIVE_USAGE_SPLIT_RE TAG_PROMPT
_strip_negative_usage_clauses _clean_str _clean_str_list _clean_bool _clean_float parse_tag_result"""),
}


def _find(tree, name):
    return next(n for n in tree.body if getattr(n, "name", None) == name)


def _library(data):
    from sayu_build.ai.retrieval import _BoundCalls

    class LibraryCalls(_BoundCalls):
        def visit_Call(self, node):
            # The only gather is the purge batch. checked_io checks paths on
            # this task and returns unprivileged coroutines for the disk pool.
            return self.generic_visit(node)

    tree = ast.parse(data)
    tree.body.insert(1, ast.parse("from plugin_ai import meme_files as _files, retrieval as _local").body[0])
    paths = next(n for n in tree.body if isinstance(n, ast.ImportFrom) and n.module == "gsuid_core.utils.path_safety")
    tree.body[tree.body.index(paths)] = ast.parse("safe_join = _files.join").body[0]
    _find(tree, "get_memes_base_path").body = ast.parse("return _files.folder().path").body
    for name in ("_write_file", "_read_file", "_move_file", "_unlink_file"):
        _find(tree, name).decorator_list = [ast.parse(
            f"_files.checked_io(write={name != '_read_file'})", mode="eval"
        ).body]
    library = _find(tree, "MemeLibrary")
    for fn in library.body:
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        reads = fn.name in {"get_record", "exists", "search", "search_scored", "search_by_text"}
        check = f"_files.folder(write={not reads})"
        if any(isinstance(n, ast.Name) and n.id == "PathEscapeError" for n in ast.walk(fn)):
            check += "\nfrom gsuid_core.utils.path_safety import PathEscapeError"
        if fn.name == "save_prepared":
            check += "\n_files.preflight(prepared, source_user)"
        offset = int(ast.get_docstring(fn) is not None)
        fn.body[offset:offset] = ast.parse(check).body
    purge = _find(library, "purge_memes")
    loop = next(i for i, node in enumerate(purge.body) if isinstance(node, ast.For))
    purge.body[loop:loop] = ast.parse("_files.purge_paths(rows)").body
    _find(tree, "write_member_payloads").body[1:1] = ast.parse("_files.folder(write=True)").body
    return ast.unparse(ast.fix_missing_locations(LibraryCalls().visit(tree)))


def _pack_migration(data):
    from sayu_build.ai.retrieval import _BoundCalls

    tree = ast.parse(data)
    session = next(n for n in tree.body if isinstance(n, ast.ImportFrom)
                   and n.module == "gsuid_core.utils.database.base_models")
    tree.body[tree.body.index(session)] = ast.parse(
        "from plugin_ai import retrieval as _local, meme_store as _store, meme_files as _files"
    ).body[0]
    run = _find(_find(tree, "_PackSql"), "run")
    decorator = run.decorator_list.pop()
    if decorator.id != "with_session" or run.args.args.pop(1).arg != "session":
        raise ValueError("unexpected migration session")
    tx = ast.parse("async with _store.transaction(AiMemePack, write=True) as session: pass").body[0]
    tx.body = run.body[1:]
    run.body[1:] = [tx]
    path = _find(tree, "_file_size").body[0]
    path.value = ast.parse("_files.join(base, relative)", mode="eval").body
    return ast.unparse(ast.fix_missing_locations(_BoundCalls().visit(tree)))


def _filter(data, declarations):
    tree = ast.parse(declarations(data, """from __future__ import annotations
from gsuid_core.i18n import t
from gsuid_core.logger import logger
""", "MemeFilter"))
    cls = _find(tree, "MemeFilter")
    evaluate = _find(cls, "_evaluate_filter")
    check = _find(cls, "check_and_filter")
    cls.body = [evaluate, check]
    # A local rejection proves check_and_filter is False even if the record
    # already exists. A positive verdict requires the host's live quota.
    start = next(i for i, n in enumerate(evaluate.body) if isinstance(n, ast.ImportFrom))
    stop = next(i for i, n in enumerate(evaluate.body) if ast.unparse(n).startswith("today_str ="))
    evaluate.body = ast.parse("_check_active()").body + evaluate.body[start:stop] + ast.parse(
        'raise _Unsupported("meme collection requires a host record store and quota")'
    ).body
    check.body.insert(1, ast.parse("_check_active()").body[0])
    # The image-only profile can prove rejections without an ORM. Full
    # profiles also count actual saved rows. Do not accept a tagging job
    # without an authorized worker to process it.
    full = ast.parse(data)
    cls = _find(full, "MemeFilter")
    cls.body.remove(_find(cls, "enqueue"))
    for fn in cls.body:
        if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        fields = {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)
                  and n.attr in {"_daily_counts", "_rejected_ids"}}
        for node in ast.walk(fn):
            if isinstance(node, ast.Attribute) and node.attr in fields:
                node.value = ast.Name("scope", ast.Load())
        offset = int(ast.get_docstring(fn) is not None)
        prelude = "_check_active()"
        if fields:
            prelude += "\nfrom plugin_ai.meme_files import counts\nscope = counts()"
        fn.body[offset:offset] = ast.parse(prelude).body
    branch = ast.parse("if _installed(): pass").body[0]
    branch.body, branch.orelse = [cls], [tree.body[-1]]
    full.body[-1:] = ast.parse("from plugin_ai.meme_store import installed as _installed").body + [branch]
    return ast.unparse(full)


def _images(data, thumb):
    tree = ast.parse(data)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and ast.unparse(node) == "buf = io.BytesIO()":
            node.value = ast.parse("_EncodedImage()", mode="eval").body
        if isinstance(node, ast.Call) and ast.unparse(node) == "Image.open(io.BytesIO(data))":
            node.func = ast.Name("_open_image", ast.Load())
            node.args = [ast.Name("data", ast.Load())]
    tree.body[2:2] = ast.parse("""
from plugin_image_io import _check_frames, _EncodedImage
from plugin_image_tools import _pixels
from sayu_compat import MAX_INPUT_IMAGE_BYTES, MAX_INPUT_PIXELS

def _partition():
    try:
        from gsuid_core import _media_scope
    except ImportError as exc:
        raise _Unsupported("meme caches require an active media scope") from exc
    return _media_scope.store().partition()

def _size(data):
    if not isinstance(data, bytes) or len(data) > MAX_INPUT_IMAGE_BYTES:
        raise _Unsupported("expected image bytes within the worker limit")

def _open_image(data):
    _size(data)
    image = Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "GIF", "WEBP", "BMP"))
    _pixels(image.size)
    return image
""").body

    def prepend(name, source):
        fn = _find(tree, name)
        pos = int(ast.get_docstring(fn) is not None)
        fn.body[pos:pos] = ast.parse(source).body

    if thumb:
        prepend("cached_thumb", "meme_id = (_partition(), meme_id)")
        prepend("remember_thumb", "_size(data)\nmeme_id = (_partition(), meme_id)")
        # Unsupported derives from ValueError and must survive thumb_or_none.
        _find(tree, "thumb_or_none").body[0].handlers.insert(
            0, ast.ExceptHandler(type=ast.Name(id="_Unsupported"), body=[ast.Raise()])
        )
        return ast.unparse(tree)

    prepare = _find(tree, "prepare_meme_image")
    pos = next(i for i, n in enumerate(prepare.body) if isinstance(n, ast.If))
    prepare.body[pos:pos] = ast.parse("""
if new_size[0] * new_size[1] * _check_frames(image) > MAX_INPUT_PIXELS:
    raise _Unsupported("resized meme exceeds the worker pixel limit")
""").body
    # Preserve the shared LRU budgets, but never return another delivery's
    # bytes or use its outbound fingerprints to suppress a local image.
    for name in ("prepare_outbound_meme_bytes", "evict_outbound_meme_cache"):
        prepend(name, "if meme_id: meme_id = (_partition(), meme_id)")
    record = _find(tree, "record_outbound_variant")
    prepend(record.name, "_size(outbound_bytes)")
    key = next(n for n in record.body if ast.unparse(n).startswith("key ="))
    key.value = ast.Tuple([ast.parse("_partition()", mode="eval").body, key.value], ast.Load())
    known = _find(tree, "is_known_outbound_meme")
    prepend(known.name, "_size(data)\nowner = _partition()")
    lock = next(n for n in known.body if isinstance(n, ast.With))
    lock.body[0].test = ast.parse(
        "any(k[0] == owner for k in _outbound_hash_owners.get(in_hash, ()))", mode="eval"
    ).body
    lock.body[-1].value = ast.parse(
        "[dh for k, (_, dh) in _outbound_variants.items() if k[0] == owner and dh is not None]", mode="eval"
    ).body
    _find(tree, "clear_outbound_meme_cache").body = ast.parse("""
global _outbound_cache_bytes
owner = _partition()
with _outbound_cache_lock:
    for key in list(_outbound_cache):
        if key[0] == owner:
            _outbound_cache_bytes -= len(_outbound_cache.pop(key))
    for key in list(_outbound_variants):
        if key[0] == owner:
            _unlink_outbound_variant_locked(key)
""").body
    return ast.unparse(tree)


def add_meme_api(files, declarations, guarded):
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
    sources = {name: verified_source(REFERENCE, f"gsuid_core/ai_core/meme/{name}.py", digest, commit=COMMIT)
               for name, digest in DIGESTS.items()}
    tables = storage(sources.pop("pack_model"), sources.pop("database_model"))
    for name, data in (sources | tables).items():
        path = f"meme/{name}.py"
        target = "plugin_ai_resources/" + path
        if name in tables:
            code = data
        elif name in _LOCAL:
            code = declarations(data, *_LOCAL[name])
            if name == "config":
                config = declarations(data, """from gsuid_core.data_store import get_res_path
from gsuid_core.utils.plugins_config.gs_config import StringConfig
""", "MEME_CONFIG_PATH meme_config")
                branch = ast.parse("if _installed(): pass").body[0]
                branch.body = ast.parse(config).body
                code += b"\nfrom plugin_ai.meme_store import installed as _installed\n" + ast.unparse(branch).encode()
        elif name == "selector":
            from sayu_build.ai.conversation import _private_tables

            code = _private_tables(data, {"_send_cooldowns", "_recent_sent"})
        elif name == "library":
            code = _library(data)
        elif name == "pack_migrate":
            code = _pack_migration(data)
        elif name == "filter":
            code = _filter(data, declarations)
        else:
            code = _images(data, name == "thumb")
        files[target] = notice.encode() + guarded(code, path)
        compile(files[target], path, "exec")
