"""Retain the pinned bundle format and pack workflow with scoped file operations."""

import ast


def build_bundle(data):
    tree = ast.parse(data)
    tree.body.insert(2, ast.parse("from plugin_ai import persona_bundle as _bundle").body[0])
    functions = {fn.name: fn for fn in tree.body if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))}
    functions["write_zip_to_dir"].body = ast.parse("_bundle.extract(data, dest)").body
    load = functions["import_bundle_dir"]
    load.body[1:1] = ast.parse("root = _bundle.inspect_tree(root, write=True)").body
    save = functions["export_persona_bundle"]
    save.body[1:1] = ast.parse("_bundle._check_write()").body
    for node in ast.walk(load):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "write_bytes":
            path = node.func.value
            operation = "put_image" if ast.unparse(path) == "folder / dest_name" else "put_profile"
            node.func = ast.parse("_bundle." + operation, mode="eval").body
            node.args.insert(0, path)
        if isinstance(node, ast.Try) and node.handlers:
            node.handlers.insert(0, ast.ExceptHandler(type=ast.Name("_Unsupported"), body=[ast.Raise()]))
    for node in ast.walk(save):
        if isinstance(node, ast.Assign) and ast.unparse(node.value) == "base / record.file_path":
            node.value = ast.parse("_bundle.meme_files.join(base, record.file_path)", mode="eval").body
        if isinstance(node, ast.Assign) and ast.unparse(node.value) == "persona.dir_path / name":
            node.value = ast.parse("_bundle.checked(persona.dir_path / name)", mode="eval").body
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "archive.write":
            node.func = ast.parse("_bundle.export_file", mode="eval").body
            node.args[:0] = [ast.Name("archive", ast.Load()), ast.Name("persona_name", ast.Load())]
        if isinstance(node, ast.If) and ast.unparse(node.test) == "sanitized is not None":
            # A malformed private configuration must never be copied into the
            # outgoing ZIP if deployment identifiers cannot be stripped.
            node.orelse = ast.parse("raise BundleError('invalid persona configuration')").body
    return ast.unparse(tree).encode()
