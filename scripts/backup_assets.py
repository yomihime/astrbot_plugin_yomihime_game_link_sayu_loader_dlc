"""Package native backup metadata and conflict analysis for private resource archives."""

import ast

from current_reference import COMMIT, REFERENCE
from sign_assets import verified_source


def _restore_port(source):
    # Keep the pinned DTOs, classifier, conflict digest, warnings and preview.
    # The worker owns all file I/O, including staged uploads. No database swap.
    tree = ast.parse(source)
    end = next(i for i, n in enumerate(tree.body) if getattr(n, "name", "") == "_extract_to")
    tree.body = tree.body[:end]
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    tree.body.extend(ast.parse("""
from gsuid_core.utils.backup import _archives
from plugin_backup_upload import PrivateUploads as _PrivateUploads
gs_data_path = Path(gs_data_path)
apply_restore = _archives.apply_restore
_driver = _PrivateUploads(_archives, UPLOAD_DIR_NAME, UPLOAD_CHUNK_SIZE, UPLOAD_STALE_S)
init_upload = _driver.init_upload
upload_session = _driver.upload_session
append_upload_chunk = _driver.append_upload_chunk
complete_upload = _driver.complete_upload
_upload_append_lock = _driver.lock
""").body)
    # Reject unowned entries before the native analyzer consults the filesystem.
    loop, = (n for n in funcs["_classify_entries"].body if isinstance(n, ast.For))
    loop.body[1:1] = ast.parse("reason = reason or _archives.rejection(e)").body
    funcs["_is_skipped_payload"].body = ast.parse("return body == BACKUP_MANIFEST_NAME").body
    funcs["preview_entries"].body[1:1] = ast.parse("_archives.check_entries(entries)").body
    opened, = (n for n in funcs["preview_restore"].body if isinstance(n, ast.With))
    opened.items[0].context_expr = ast.parse("_archives.open_zip(zip_path)", mode="eval").body
    body = ast.unparse(tree) + "\n"
    compile(body, "restore.py", "exec")
    return body


def verified_backup(reference=REFERENCE):
    def read(name, digest):
        return verified_source(reference, "gsuid_core/utils/backup/" + name, digest, commit=COMMIT)

    manifest = read("zip_manifest.py", "a4f6c0c22c5c0415d97cb5ef31619022adf6b1c3edcca26c9d5d8dbb14b4343a")
    restore = read("restore.py", "b7661d54b0a6358e9ad2e600b23c9c546bcd303edf2fc1faf432bbac01186582")
    stats = read("dir_stats.py", "a7ed7c8230df2ecff1835e8b5ccbd0dd1182b6bc0d5f7e279b309ca2912a9033")

    # Check the directory before a cache hit as well as on every descent.
    # A Windows junction is a directory even with follow_symlinks=False.
    tree = ast.parse(stats)
    tree.body.extend(ast.parse(
        "from gsuid_core.utils.backup import _check_active, _check_stats"
    ).body)
    functions = {fn.name: fn for fn in tree.body if isinstance(fn, ast.FunctionDef)}
    for name in ("dir_stats", "_scan_dir_stats", "clear_dir_stats_cache"):
        func = functions[name]
        pos = int(ast.get_docstring(func) is not None)
        guard = "_check_active()" if name == "clear_dir_stats_cache" else "path = _check_stats(path)"
        func.body[pos:pos] = ast.parse(guard).body
    functions["dir_stats"].body[-1:-1] = ast.parse("_check_active()").body
    link, = (node for node in ast.walk(functions["_scan_dir_stats"])
             if isinstance(node, ast.If) and ast.unparse(node.test) == "entry.is_symlink()")
    # Windows DirEntry.stat() reports zero links even for a normal file.
    link.test = ast.parse(
        "entry.is_symlink() or entry.is_junction() or "
        "(entry.is_file(follow_symlinks=False) and Path(entry.path).lstat().st_nlink != 1)",
        mode="eval",
    ).body
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
    return {
        "plugin_backup_ports/zip_manifest.py": notice.encode() + manifest,
        "plugin_backup_ports/restore.py": (notice + _restore_port(restore)).encode(),
        "plugin_backup_ports/dir_stats.py": (notice + ast.unparse(tree) + "\n").encode(),
    }
