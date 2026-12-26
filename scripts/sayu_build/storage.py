"""Retain the pinned JSONL queue, shard format, readers and counting policy."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source
from sayu_build.trace import verified_traces


def verified_day_store(reference=REFERENCE):
    source = verified_source(
        reference, "gsuid_core/day_jsonl_store.py",
        "d1d77c73d86f572db8c5acb3d8b8e06582032c0eb2be2f4268d02f4cad42c0b3", commit=COMMIT,
    )
    tree = ast.parse(source)
    functions = {fn.name: fn for fn in tree.body if isinstance(fn, ast.FunctionDef)}

    # Check both the caller's paths and the concrete files selected later by
    # the background writer. The core shutdown hook alone can be skipped on
    # an aborted plugin import, so the runtime owns the final drain as well.
    functions["_register_shutdown"].body = ast.parse("_scope.register_shutdown()").body
    functions["_delete_trace_day"].body = ast.parse("_scope.delete_day(child)").body
    functions["purge_expired_days"].body[:0] = ast.parse("root = _scope.cleanup_root(root)").body
    for name in ("day_dir", "legacy_jsonl_path"):
        functions[name].body[:0] = ast.parse(
            "root = _scope.directory(root)\n"
            "date_str = parse_iso_date(date_str, default_today=False)"
        ).body
    functions["day_dir"].body[-1] = ast.parse("return _scope.directory(root / date_str)").body[0]
    functions["shard_files"].body[:0] = ast.parse("day = _scope.directory(day)").body
    for name in (
        "ingest_jsonl_file", "_ingest_ids", "last_record_in_file", "count_jsonl_lines",
        "iter_jsonl_records_reversed", "_file_size", "_read_count_sidecar",
        "_write_count_sidecar", "_count_newlines_from",
    ):
        functions[name].body[:0] = ast.parse("path = _scope.file(path)").body
    for node in ast.walk(functions["iter_jsonl_records_reversed"]):
        if isinstance(node, ast.Yield):
            node.value = ast.Call(ast.parse("_scope.record", mode="eval").body, [node.value], [])
    for name, target in (("_flush_batch", "(path, lines)"), ("shard_files", "path")):
        loop, = (n for n in functions[name].body
                 if isinstance(n, ast.For) and ast.unparse(n.target) == target)
        guard = "if path.suffix == '.jsonl': _scope.file(path)" if name == "shard_files" else "_scope.file(path)"
        loop.body[:0] = ast.parse(guard).body
    functions["_write_count_sidecar"].body[:0] = ast.parse(
        "_scope.file(path.with_name('count.tmp'))"
    ).body
    functions["enqueue_day_jsonl"].decorator_list.append(
        ast.parse("_scope.producer", mode="eval").body
    )
    enqueue = functions["enqueue_day_jsonl"].body
    before_writer = next(i for i, stmt in enumerate(enqueue) if ast.unparse(stmt) == "_ensure_writer()")
    enqueue[before_writer:before_writer] = ast.parse(
        "root = _scope.directory(root)\n"
        "_scope.file(root / day / INDEX_NAME)\n"
        "_scope.file(root / day / (shard_key(trace_id) + '.jsonl'))"
    ).body
    init = ast.parse(
        "from plugin_day_store import DayStoreScope\n"
        "_scope = DayStoreScope(drain_day_jsonl_writes)"
    ).body
    pos = tree.body.index(functions["enqueue_day_jsonl"])
    tree.body[pos:pos] = init
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
    port = notice + ast.unparse(tree) + "\n"
    compile(port, "day_jsonl_store.py", "exec")
    return {"lifecycle_ports/day_jsonl_store.py": port.encode(), **verified_traces(reference, tree)}
