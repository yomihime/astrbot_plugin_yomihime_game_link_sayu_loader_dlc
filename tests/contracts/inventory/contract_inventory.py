"""Index the pinned native Python surface and its static consumers without importing it."""

import ast
import hashlib
import json
import zipfile
import warnings
from collections import defaultdict
from pathlib import Path

from contracts.inventory.baseline import probes_by_symbol
from contracts.inventory.current import current_probes
from contracts.inventory.limits import CURRENT_LIMITS, PROBE_LIMITS
from contracts.inventory.sources import ROOT, documented_imports, parse

REFERENCE = "96cd7353be3100ff982bccc33e554961837c778e"
SOURCE_INDEX = "c538fa380d3b5ed12afc013be0e6218d1f75e47eb33d19c3fab87b229b487ff0"


def files(root, *, current=False):
    from contracts.support.reference import COMMIT, SOURCE_INDEX as CURRENT_INDEX

    reference, expected = (COMMIT, CURRENT_INDEX) if current else (REFERENCE, SOURCE_INDEX)
    entries = []
    sources = list((root / "gsuid_core").rglob("*.py"))
    if current:
        sources.extend((root / "packages/gscore-sdk/gscore_sdk").rglob("*.py"))
    for path in sources:
        if "plugins" in path.relative_to(root).parts[:2]:
            continue  # Native test runners may stage a plugin here.
        data = path.read_bytes().replace(b"\r\n", b"\n")
        sha = hashlib.sha1(
            b"blob " + str(len(data)).encode() + b"\0" + data
        ).hexdigest()
        entries.append((path.relative_to(root).as_posix(), sha))
    payload = "".join(f"{path} {sha}\n" for path, sha in sorted(entries))
    if hashlib.sha256(payload.encode()).hexdigest() != expected:
        raise ValueError(
            f"GsCore sources differ from {reference} ({len(entries)} files)"
        )
    return [root / name for name, _ in sorted(entries)]


def consumers():
    result = defaultdict(set)
    locks = json.loads((ROOT / "profiles/lock.json").read_bytes())
    for key, lock in locks.items():
        digest = lock["snapshot_sha256"]
        archive = ROOT / ".sayu-local" / "runtime" / f"{lock['package']}-{digest}.zip"
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"{key} differs from its pinned archive")
            stream.seek(0)
            with zipfile.ZipFile(stream) as zipped:
                for name in zipped.namelist():
                    if not name.endswith(".py"):
                        continue
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", SyntaxWarning)
                        tree = ast.parse(zipped.read(name), filename=name)
                    for node in ast.walk(tree):
                        if isinstance(node, ast.ImportFrom) and (
                            node.module or ""
                        ).startswith(("gsuid_core", "gscore_sdk")):
                            for item in node.names:
                                result[f"{node.module}.{item.name}"].add(key)
                        if isinstance(node, ast.Import):
                            for item in node.names:
                                if item.name.startswith(("gsuid_core", "gscore_sdk")):
                                    result[item.name].add(key)
    return result


def symbols(body, prefix="", referenced=frozenset()):
    def exposed(name):
        return not name.startswith("_") or prefix + name in referenced

    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if exposed(node.name) or (
                prefix and node.name.startswith("__") and node.name.endswith("__")
            ):
                name = prefix + node.name
                kind = type(node).__name__
                if any(
                    ast.unparse(decorator) in {"overload", "typing.overload", "typing_extensions.overload"}
                    for decorator in node.decorator_list
                ):
                    kind = "overload"
                yield name, node, kind
                if isinstance(node, ast.ClassDef):
                    yield from symbols(node.body, name + ".", referenced)
        elif isinstance(node, (ast.AnnAssign, ast.Assign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and exposed(target.id):
                    yield prefix + target.id, node, "attribute"
        elif isinstance(node, (ast.Import, ast.ImportFrom)) and not prefix:
            for item in node.names:
                name = item.asname or item.name.split(".", 1)[0]
                if exposed(name):
                    yield name, node, "import"
        elif isinstance(node, ast.TypeAlias) and exposed(node.name.id):
            yield prefix + node.name.id, node, "type_alias"
        elif isinstance(node, (ast.If, ast.Try, ast.TryStar)):
            yield from symbols(node.body, prefix, referenced)
            yield from symbols(node.orelse, prefix, referenced)
            if isinstance(node, (ast.Try, ast.TryStar)):
                for handler in node.handlers:
                    yield from symbols(handler.body, prefix, referenced)
                yield from symbols(node.finalbody, prefix, referenced)


def import_guards(tree):
    """Identify declarations that normal imports of the reference will not execute."""
    guards = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        test = ast.unparse(node.test)
        if test in {"TYPE_CHECKING", "typing.TYPE_CHECKING", "typing_extensions.TYPE_CHECKING"}:
            condition = "type_checking"
        elif test in {"__name__ == '__main__'", "'__main__' == __name__"}:
            condition = "script_entry"
        else:
            continue
        for statement in node.body:
            for child in ast.walk(statement):
                guards.setdefault(child, condition)
    return guards


def explicit_exports(tree):
    """Read top-level literal __all__ declarations from the locked reference."""
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
                names = ast.literal_eval(node.value)
                if not isinstance(names, (list, tuple)) or not all(isinstance(n, str) for n in names):
                    raise ValueError("unexpected __all__ in pinned plugin API inventory")
                return frozenset(names)
    return None


def proof_index():
    """Keep the single-probe lookup used by existing inventory consumers."""
    return {name: paths[-1].partition("::")[0] for name, paths in probes_by_symbol().items()}


def behavior_sample(target):
    # Shared test files can exercise unrelated grants or reference revisions.
    # Keep the scenario as the key for limits and expose a real path to callers.
    path, _, case = target.partition("::")
    scope = case or Path(path).stem.removesuffix("_contract")
    sample = {"probe": path, "scope_and_gap": PROBE_LIMITS[scope]}
    if case:
        sample["scenario"] = case
    return sample


def contract_record(symbol, kind, node, probe):
    paths = [probe] if isinstance(probe, str) else (probe or [])
    if kind == "overload":
        paths = []
    samples = [behavior_sample(target) for target in paths]
    probe = samples[-1]["probe"] if samples else None
    record = {"symbol": symbol, "kind": kind, "behavior_probe": probe, "behavior_samples": samples}
    definition = symbol
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        definition += "(" + ast.unparse(node.args) + ")"
        if node.returns is not None:
            definition += " -> " + ast.unparse(node.returns)
    elif isinstance(node, ast.ClassDef) and node.bases:
        definition += "(" + ", ".join(map(ast.unparse, node.bases)) + ")"
    elif isinstance(node, ast.AnnAssign):
        definition += ": " + ast.unparse(node.annotation)
    elif isinstance(node, (ast.Import, ast.ImportFrom, ast.TypeAlias)):
        definition = ast.unparse(node)
    record["native_declaration"] = definition
    if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        documentation = ast.get_docstring(node)
        if documentation:
            record["native_doc_summary"] = documentation.split("\n\n", 1)[0]
            record["docstring_has_usage_example"] = any(
                marker in documentation for marker in ("使用范例", "使用示例", "Example:", "Examples:", ">>> ")
            )
    if probe is None:
        record["loader_status"] = "unverified"
        record["gap"] = (
            "This overload has no input-specific comparison indexed."
            if kind == "overload" else "No symbol-level native comparison indexed."
        )
    else:
        record["loader_status"] = "sampled"
        record["scope_and_gap"] = record["behavior_samples"][-1]["scope_and_gap"]
    return record


def annotate_current(record):
    """Indexing a handler's behavior does not establish direct importability."""
    samples = record["behavior_samples"]
    for sample in samples:
        target = sample["probe"]
        if "scenario" in sample:
            target += "::" + sample["scenario"]
        if target in CURRENT_LIMITS:
            sample["scope_and_gap"] = CURRENT_LIMITS[target]
    if not samples:
        return
    record["scope_and_gap"] = samples[-1]["scope_and_gap"]
    if record["symbol"] == "gsuid_core.utils.cookie_manager.add_ck._deal_ck":
        record["loader_status"] = "internal_only"
        record["gap"] = (
            "Invoked behind the private owner guard and output filter. "
            "The native raw credential-bearing summary is not a public worker export."
        )


def check_probe_targets(probes, declarations):
    missing = probes.keys() - declarations
    if missing:
        raise ValueError("No pinned implementation for " + ", ".join(sorted(missing)))


def run_case(parser):
    parser.add_argument("reference", type=Path)
    parser.add_argument("--current", action="store_true", help="Use the 0.13.0 pin and only its own probes")
    parser.add_argument(
        "--contracts", action="store_true",
        help="Emit a JSON line for each native declaration with its behavior and limits",
    )
    parser.add_argument(
        "--observe-loader", type=Path, metavar="PYTHON",
        help="With --contracts, inspect the same names from inside an isolated packaged worker",
    )
    parser.add_argument("--worker", type=Path, help="Derive the offline fixture from this sealed worker")
    parser.add_argument("--worker-sha256", help="Expected digest of the sealed worker")
    args = parser.parse_args()
    if args.observe_loader and not args.contracts:
        parser.error("--observe-loader requires --contracts")
    if bool(args.worker) != bool(args.worker_sha256) or (args.worker and not args.observe_loader):
        parser.error("--worker and --worker-sha256 must be used together with --observe-loader")
    from contracts.support.reference import COMMIT

    sources = files(args.reference, current=args.current)
    mys_dir = args.reference / "gsuid_core/utils/api/mys"
    uses = consumers()
    guides = {}
    if args.current:
        from contracts.mys.mys_models_contract import declared_imports

        proofs = current_probes(request_imports=declared_imports(mys_dir))
        guides = documented_imports(args.reference)
    else:
        proofs = probes_by_symbol(mys_dir)
    linked = set()
    referenced = set(uses) | set(proofs) | set(guides)
    # Include the containing class when a probe exercises a nested private method.
    referenced.update(name.rpartition(".")[0] for name in tuple(referenced))
    if not args.contracts:
        print("symbol\tkind\tsource\tline\texplicit_plugin_imports\tbehavior_probe")
    declarations = defaultdict(list)
    records = []
    for path in sources:
        rel = path.relative_to(args.reference)
        location = rel.relative_to("packages/gscore-sdk") if rel.parts[0] == "packages" else rel
        module = ".".join(location.with_suffix("").parts).removesuffix(".__init__")
        tree = parse(path)
        exports = explicit_exports(tree)
        guards = import_guards(tree) if args.contracts else {}
        prefix = module + "."
        local_names = {name[len(prefix):] for name in referenced if name.startswith(prefix)}
        local_names.update(exports or ())
        members = list(symbols(tree.body, referenced=local_names))
        for name, node, kind in [("", tree, "module"), *members]:
            line = getattr(node, "lineno", 1)
            symbol = module + ("." + name if name else "")
            if kind != "overload" and symbol in proofs:
                linked.add(symbol)
            if args.contracts:
                record = contract_record(symbol, kind, node, proofs.get(symbol))
                if node in guards:
                    record["native_import_guard"] = guards[node]
                if args.current:
                    annotate_current(record)
                record.update(reference_commit=COMMIT if args.current else REFERENCE,
                              native_source=rel.as_posix(), line=line,
                              fixed_plugin_imports=sorted(uses[symbol]))
                if args.current:
                    record["documented_imports"] = guides.get(symbol, [])
                    if not name:
                        declared = {member for member, _, _ in members}
                        unresolved = {
                            key: places for key, places in guides.items()
                            if key.rpartition(".")[0] == symbol
                            and key.rpartition(".")[2] not in declared
                            and not path.with_name(key.rpartition(".")[2] + ".py").is_file()
                            and not (path.parent / key.rpartition(".")[2] / "__init__.py").is_file()
                        }
                        if unresolved:
                            record["guide_examples_without_static_declarations"] = unresolved
                record["listed_in_module_all"] = None if exports is None or not name else name in exports
                if exports is not None and not name:
                    record["module_all"] = sorted(exports)
                if args.observe_loader:
                    if name:
                        declarations[module].append(name)
                    else:
                        declarations[module] = []
                    records.append((module, name, record))
                else:
                    print(json.dumps(record, ensure_ascii=False))
                continue
            print(
                symbol,
                kind,
                rel.as_posix(),
                line,
                ",".join(sorted(uses[symbol])),
                proofs[symbol][-1] if kind != "overload" and symbol in proofs else "unverified",
                sep="\t",
            )
    check_probe_targets(proofs, linked)
    if args.observe_loader:
        from contracts.runtime.surface_observation import observe

        reexports = set()
        if args.current:
            from sayu_build.imports import verified_exports

            reexports = {f"{m}.{n}" for m, names in verified_exports().items() for n in names}

        digest, observations = observe(
            declarations, args.observe_loader, worker=args.worker, expected_digest=args.worker_sha256,
            explicit_imports=[
                row["symbol"] for _, _, row in records
                if row["fixed_plugin_imports"] or row.get("documented_imports") or row["listed_in_module_all"]
                or row["symbol"] in reexports or (
                    row["kind"] == "import" and row["native_declaration"].startswith(
                        ("from .", "from gsuid_core.", "from gscore_sdk.")
                    )
                ) or (
                    row["kind"] not in ("module", "import")
                    and not any(part.startswith("_") for part in row["symbol"].split("."))
                )
            ],
        )
        for module, name, record in records:
            observation = observations[module]
            state = observation["module"]
            if state == "imported" and name:
                state = observation["members"][name]
                if name in observation["dynamic"]:
                    record["explicit_lookup"] = observation["dynamic"][name]
            record.update(worker_lookup=state, probe_worker_sha256=digest)
            if args.worker:
                record["source_worker_sha256"] = args.worker_sha256
            if "error_type" in observation:
                record["import_error_type"] = observation["error_type"]
            print(json.dumps(record, ensure_ascii=False))
