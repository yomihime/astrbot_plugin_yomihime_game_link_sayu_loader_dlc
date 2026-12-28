"""Collect static resource declarations from the checksum-verified game archive."""

import ast
from hashlib import file_digest, sha256
import json
import re
from zipfile import ZipFile

IMAGE = re.compile(
    r"https://[A-Za-z0-9.-]+/[A-Za-z0-9_./%~-]+\.(?:png|jpe?g|webp|gif|avif)", re.I
)
DIRECTORY = re.compile(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*")


def published_images(snapshot, lock, policy, registry):
    """Bind the reviewed image checksums to IDs in the locked source archive."""
    spec = policy.get("published_images")
    if not spec:
        return {}
    with snapshot.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != lock["snapshot_sha256"]:
            raise ValueError("image catalog requires the pinned source archive")
        stream.seek(0)
        with ZipFile(stream) as archive:
            identifiers = json.loads(archive.read(spec["source_ids"]))
    body = (registry / spec["ledger"]).read_bytes().replace(b"\r\n", b"\n")
    if sha256(body).hexdigest() != spec["ledger_sha256"]:
        raise ValueError("published image checksums changed")
    rows = json.loads(body)["objects"]
    result = {}
    for key, (size, checksum, width, height) in sorted(rows.items()):
        if (
            key not in identifiers
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key)
            or type(size) is not int
            or not 0 < size <= 256 * 1024
            or not re.fullmatch(r"[0-9a-f]{64}", checksum)
            or any(
                type(side) is not int or not 0 < side <= 512 for side in (width, height)
            )
        ):
            raise ValueError("invalid published image record")
        result[spec["origin_directory"] + "/" + key + ".png"] = (
            size,
            checksum,
            width,
            height,
        )
    return result


_DOWNLOAD_CORE = "gsuid_core.utils.download_resource.download_core"


def _scope_nodes(scope):
    """Look inside startup guards, try blocks and async contexts, never other scopes."""
    pending = list(reversed(scope.body))
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        yield node
        pending.extend(reversed(list(ast.iter_child_nodes(node))))


def _declarations(scope):
    """Only inspect direct declarations. Never import or evaluate plugin code."""
    constants, imports, modules = {}, set(), set()
    for node in _scope_nodes(scope):
        if isinstance(node, ast.ImportFrom) and not node.level:
            for item in node.names:
                name = item.asname or item.name
                if node.module == _DOWNLOAD_CORE and item.name == "download_all_file":
                    imports.add(name)
                elif node.module == _DOWNLOAD_CORE.rpartition(".")[0] and item.name == "download_core":
                    modules.add(name)
        elif isinstance(node, ast.Import):
            for item in node.names:
                if item.name == _DOWNLOAD_CORE and item.asname:
                    modules.add(item.asname)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = node.value if target.id not in constants else None
    return constants, imports, modules


def _mirror_maps(tree, package):
    """Match literal owner and directory arguments of the imported mirror API."""
    globals_, imported, namespaces = _declarations(tree)
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        local, names, modules = _declarations(fn)
        names.update(imported)
        modules.update(namespaces)
        if not names and not modules:
            continue
        bindings = {**globals_, **local}
        for arg in [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]:
            bindings[arg.arg] = None
        names.difference_update(bindings)
        modules.difference_update(bindings)
        for call in _scope_nodes(fn):
            if not isinstance(call, ast.Call):
                continue
            func = call.func
            if isinstance(func, ast.Attribute):
                if not (func.attr == "download_all_file" and isinstance(func.value, ast.Name)
                        and func.value.id in modules):
                    continue
            elif not isinstance(func, ast.Name) or func.id not in names:
                continue
            if any(isinstance(arg, ast.Starred) for arg in call.args):
                continue
            params = dict(zip(("plugin_name", "EPATH_MAP"), call.args))
            if any(kw.arg is None or kw.arg in params for kw in call.keywords):
                continue
            params.update((kw.arg, kw.value) for kw in call.keywords)
            owner = params.get("plugin_name")
            mapping = params.get("EPATH_MAP")
            if isinstance(owner, ast.Name):
                owner = bindings.get(owner.id)
            if isinstance(mapping, ast.Name):
                mapping = bindings.get(mapping.id)
            if isinstance(owner, ast.Constant) and owner.value == package and isinstance(mapping, ast.Dict):
                yield mapping


def _constant_string(node, bindings):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return bindings.get(node.id)
    if not isinstance(node, ast.JoinedStr):
        return None
    parts = []
    for item in node.values:
        if isinstance(item, ast.FormattedValue):
            if (
                item.conversion != -1
                or item.format_spec
                or not isinstance(item.value, ast.Name)
            ):
                return None
            part = bindings.get(item.value.id)
        elif isinstance(item, ast.Constant) and isinstance(item.value, str):
            part = item.value
        else:
            return None
        if part is None:
            return None
        parts.append(part)
    return "".join(parts)


def _static_table_images(tree):
    """Resolve adjacent module-level literal tables without executing plugin code."""
    bindings = {}
    for statement in tree.body:
        if not (
            isinstance(statement, ast.Assign)
            and len(statement.targets) == 1
            and isinstance(statement.targets[0], ast.Name)
        ):
            bindings.clear()
            continue
        value = statement.value
        # Calls, attribute lookups, comprehensions and assignments inside an
        # expression can change names. Only descend into plain literal tables.
        literal_types = (
            ast.Constant,
            ast.Name,
            ast.Load,
            ast.List,
            ast.Tuple,
            ast.Dict,
            ast.JoinedStr,
            ast.FormattedValue,
        )
        nodes = list(ast.walk(value))
        if any(
            not isinstance(n, literal_types)
            or (isinstance(n, ast.Name) and n.id not in bindings)
            or (
                isinstance(n, ast.FormattedValue)
                and (n.conversion != -1 or n.format_spec)
            )
            for n in nodes
        ):
            bindings.clear()
            continue
        for node in nodes:
            if isinstance(node, ast.JoinedStr):
                resolved = _constant_string(node, bindings)
                if resolved and len(resolved) <= 2048 and IMAGE.fullmatch(resolved):
                    yield resolved
        text = _constant_string(value, bindings)
        target = statement.targets[0].id
        if text is not None and len(text) <= 2048:
            bindings[target] = text
        else:
            bindings.pop(target, None)


def _stream_objects(body, declaration, mirrors, package):
    if sha256(body).hexdigest() != declaration["sha256"]:
        raise ValueError("static stream declaration changed")
    fn = next(
        n
        for n in ast.parse(body).body
        if isinstance(n, ast.AsyncFunctionDef) and n.name == declaration["function"]
    )
    assignments = {
        n.targets[0].id: n.value
        for n in ast.walk(fn)
        if isinstance(n, ast.Assign)
        and len(n.targets) == 1
        and isinstance(n.targets[0], ast.Name)
    }
    template = assignments[declaration["url"]]
    table_node = next(
        n.value
        for n in fn.body
        if isinstance(n, ast.Assign)
        and isinstance(n.targets[0], ast.Name)
        and n.targets[0].id == declaration["origins"]
        and isinstance(n.value, ast.Dict)
    )
    table = ast.literal_eval(table_node)
    # A source-literal mirror, the owning package and the approved object must
    # resolve to the same exact upstream GET URL in the pinned source.
    if not any(
        isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "stream"
        and len(n.args) == 2
        and isinstance(n.args[0], ast.Constant)
        and n.args[0].value == "GET"
        and isinstance(n.args[1], ast.Name)
        and n.args[1].id == declaration["url"]
        for n in ast.walk(fn)
    ):
        raise ValueError("missing upstream streaming GET")
    for base in sorted(set(table.values())):
        if base.rstrip("/") not in mirrors:
            continue
        bindings = {
            declaration["origin_parameter"]: base,
            declaration["package_parameter"]: package,
        }
        url = _constant_string(template, bindings)
        if url != base + package + "/" + declaration["object"]:
            raise ValueError("invalid static stream declaration")
        yield url, declaration["mime"], declaration["bytes"]


def _platform_binding(tree, body, spec):
    if sha256(body).hexdigest() != spec["sha256"]:
        raise ValueError("platform directory declaration changed")
    assignments = [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == spec["binding"]
            for target in node.targets
        )
    ]
    if not (
        len(assignments) == 1
        and isinstance(call := assignments[0], ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == spec["resolver"]
        and not (call.args or call.keywords)
        and any(
            isinstance(fn, ast.FunctionDef) and fn.name == spec["resolver"]
            for fn in tree.body
        )
    ):
        raise ValueError("missing pinned platform resolver")


def _collect_platform_indexes(keys, spec, origins, package, indexes):
    for key in keys:
        if not isinstance(key, ast.JoinedStr) or not any(
            isinstance(part, ast.FormattedValue) for part in key.values
        ):
            continue
        for target, platform in spec["targets"].items():
            path = _constant_string(key, {spec["binding"]: platform})
            # Require the platform to occupy a complete path component. Static
            # literals elsewhere in the route stay subject to the normal grammar.
            if not path or path.split("/").count(platform) != 1:
                continue
            if not re.fullmatch(r"[a-zA-Z0-9_-]+(?:\.[0-9]+)?", platform):
                raise ValueError("invalid platform directory")
            if not DIRECTORY.fullmatch(
                "/".join("platform" if p == platform else p for p in path.split("/"))
            ):
                raise ValueError("invalid platform resource index")
            indexes.setdefault(target, set()).update(
                f"{origin}/{package}/{path}/" for origin in origins
            )


def from_snapshot(
    path, lock, *, stream_objects=None, platform_indexes=None, policy=None, directories_only=False
):
    images, directories = set(), set()
    with path.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != lock["snapshot_sha256"]:
            raise ValueError("resource declarations require the pinned source archive")
        stream.seek(0)
        with ZipFile(stream) as source:
            for name in source.namelist():
                if not name.endswith(".py") or (
                    name != lock["package"] + ".py" and not name.startswith(lock["package"] + "/")
                ):
                    continue
                body = source.read(name)
                declaration = (policy or {}).get("stream_object", {})
                if stream_objects is not None and name == declaration.get(
                    "declaration"
                ):
                    stream_objects.extend(
                        _stream_objects(
                            body, declaration, policy["bulk_mirrors"], lock["package"]
                        )
                    )
                if b"download_all_file" not in body and (directories_only or b"https://" not in body):
                    continue
                tree = ast.parse(body)
                platform_spec = (policy or {}).get("platform_indexes", {})
                platform_source = (
                    platform_indexes is not None
                    and name == platform_spec.get("declaration")
                )
                if platform_source:
                    _platform_binding(tree, body, platform_spec)
                for mapping in _mirror_maps(tree, lock["package"]):
                    if platform_source:
                        _collect_platform_indexes(
                            mapping.keys, platform_spec, policy["bulk_mirrors"],
                            lock["package"], platform_indexes,
                        )
                    directories.update(
                        key.value for key in mapping.keys
                        if isinstance(key, ast.Constant) and isinstance(key.value, str)
                        and DIRECTORY.fullmatch(key.value)
                    )
                if directories_only:
                    continue
                images.update(_static_table_images(tree))
                fragments = {
                    id(value)
                    for n in ast.walk(tree)
                    if isinstance(n, ast.JoinedStr)
                    for value in n.values
                }
                images.update(
                    node.value
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Constant)
                    and id(node) not in fragments
                    and isinstance(node.value, str)
                    and IMAGE.fullmatch(node.value)
                )
    if (policy or {}).get("stream_object") and len(stream_objects) != len(
        policy["bulk_mirrors"]
    ):
        raise ValueError("incomplete source declaration for static stream")
    if platform_indexes is not None and (
        spec := (policy or {}).get("platform_indexes")
    ):
        if set(platform_indexes) != set(spec["targets"]):
            raise ValueError(
                "incomplete source declaration for platform resource indexes"
            )
    return sorted(images), sorted(directories)
