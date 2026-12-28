"""Verify the imports and callable forms used in GsCore guides and unmodified plugins."""

import argparse
import asyncio
from contextlib import nullcontext
import hashlib
import importlib
import inspect
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.inventory.contract_inventory import consumers  # noqa: E402
from contracts.support.reference import COMMIT, REFERENCE, copy_reference  # noqa: E402
from sayu_build.imports import verified_exports  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.inventory.plugin_documents import documented_imports  # noqa: E402


def public_declarations(reference):
    """Check author APIs even when no example happens to import them."""
    from contracts.inventory.contract_inventory import files, import_guards, symbols
    from contracts.inventory.syntax import parse

    core = set("""
        app_life aps bot config data_store global_val gss handler i18n load_template
        logger meta_plugins models plugin_package_finder pool security_manager
        segment server subscribe sv trigger trigger_index utils
    """.split())
    for path in files(reference, current=True):
        relative = path.relative_to(reference)
        if relative.parts[0] == "packages":
            relative = relative.relative_to("packages/gscore-sdk")
        module = ".".join(relative.with_suffix("").parts).removesuffix(".__init__")
        parts = module.split(".")
        if len(parts) < 2 or any(part.startswith("_") for part in parts):
            continue
        if parts[0] == "gsuid_core" and parts[1] not in core:
            continue
        if path.stem.endswith("_test"):
            continue
        tree = parse(path)
        guarded = import_guards(tree)
        for name, node, kind in symbols(tree.body):
            if (kind in ("FunctionDef", "AsyncFunctionDef", "ClassDef")
                    and not name.startswith("_") and "." not in name and node not in guarded):
                yield f"{module}.{name}"

def default_shape(value):
    """Retain literal distinctions without serializing runtime objects or text."""
    if value is inspect.Parameter.empty:
        return "required"
    if value is None:
        return "none"
    if type(value) in (bool, int, float, str):
        return [type(value).__name__, hashlib.sha256(repr(value).encode()).hexdigest()]
    if type(value) in (dict, tuple, list, set, frozenset):
        return [type(value).__name__, len(value)]
    return "object"


def declaration(item):
    try:
        signature = inspect.signature(item)
    except (ValueError, TypeError):
        return None
    params = list(signature.parameters.values())
    # A variadic __new__ in front of a typed __init__ hides the real contract
    # from inspect.signature(cls). Use the initializer on both sides.
    if (inspect.isclass(item) and item.__init__ is not object.__init__
            and inspect.isfunction(item.__init__) and inspect.isfunction(item.__new__)):
        params = list(inspect.signature(item.__init__).parameters.values())[1:]
    # A wrapped database method's original function receives an extra argument
    # from the framework. It is never supplied by the plugin at the call site.
    if params and params[0].name == "session":
        def injector(value):
            fn = getattr(value, "__code__", None)
            return fn and fn.co_qualname in ("_session_wrapper.<locals>.wrapper", "session_decorator.<locals>.wrapper")

        if injector(inspect.unwrap(item, stop=injector)):
            params = params[1:]
    return {
        "async": inspect.iscoroutinefunction(item),
        "args": [[p.name if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD) else None, p.kind.name,
                  default_shape(p.default)] for p in params],
    }


def load(symbol):
    path, _, name = symbol.rpartition(".")
    module = importlib.import_module(path)
    try:
        return getattr(module, name)
    except AttributeError:
        # A from-import can also load a submodule from its package.
        return importlib.import_module(symbol)


def observe(names):
    result = {}
    for name in names:
        try:
            value = load(name)
        except ModuleNotFoundError as error:
            if error.name != name:
                raise
            result[name] = {"error": "missing export"}
            continue
        entry = result[name] = {"callable": callable(value)}
        if callable(value):
            entry["signature"] = declaration(value)
        if inspect.isclass(value):
            methods = entry["methods"] = {}
            for key in dict.fromkeys(key for base in value.__mro__ for key in vars(base)):
                if key.startswith("_"):
                    continue
                member = inspect.getattr_static(value, key)
                if isinstance(member, (staticmethod, classmethod)):
                    member = member.__get__(None, value)
                if inspect.isfunction(member) or inspect.ismethod(member):
                    methods[key] = declaration(member)
    return result


def observe_aliases():
    """Re-exported loggers, models, registries and other values must be shared."""
    results = {}
    for module, exports in verified_exports().items():
        for name, (source, member) in exports.items():
            path = f"{module}.{name}"
            original = importlib.import_module(source) if member is None else load(f"{source}.{member}")
            results[path] = load(path) is original
    return results


async def child(side, worker, names):
    sys.addaudithook(offline)
    if side == "loader":
        sys.path.insert(0, str(worker))
        from plugin_runtime import PluginRuntime
        from sayu_compat import install
        from service_settings import management_scope

        data = Path.cwd() / "data"
        install("fixture", "", data, runtime_mode="package")
        runtime = PluginRuntime(data)
        runtime.install(Path.cwd(), "fixture")
        scope = management_scope(writable=True)
    else:
        sys.path.insert(0, str(Path.cwd()))
        from gsuid_core.utils.database import base_models

        await base_models.init_database()
        scope = nullcontext()
    try:
        with scope:
            return {"imports": observe(names), "aliases": observe_aliases()}
    finally:
        if side == "loader":
            await runtime.stop()
        else:
            await base_models.engine.dispose()


def compare(reference, actual):
    for name, item in reference.items():
        other = actual[name]
        if "error" in item or "error" in other:
            if item != other:
                yield name, "import"
            continue
        if item["callable"] != other["callable"]:
            yield name, "callable"
        elif item.get("signature") and item["signature"] != other.get("signature"):
            yield name, "signature"
        for method, signature in item.get("methods", {}).items():
            if signature and signature != other.get("methods", {}).get(method):
                yield name + "." + method, "method"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--worker-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--child", choices=("native", "loader"), help=argparse.SUPPRESS)
    parser.add_argument(
        "--public-api", action="store_true",
        help="also check top-level SDK, plugin runtime and utility declarations",
    )
    args = parser.parse_args()
    worker = args.worker.resolve()
    if hashlib.sha256(worker.read_bytes()).hexdigest() != args.worker_sha256:
        parser.error("unexpected worker")
    if args.child:
        names = json.loads(Path("imports.json").read_bytes())
        result = asyncio.run(child(args.child, worker, names))
        args.output.write_text(json.dumps(result), encoding="utf8")
        return

    names = set(documented_imports(REFERENCE)) | set(consumers())
    if args.public_api:
        names.update(public_declarations(REFERENCE))
    names = sorted(names)
    payload = {"reference": COMMIT, "worker_sha256": args.worker_sha256}
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        copy_reference(REFERENCE, root / "native")
        (root / "loader").mkdir()
        for side, exe in (("native", sys.executable), ("loader", args.loader_python.resolve())):
            path = root / side
            (path / "imports.json").write_text(json.dumps(names), encoding="utf8")
            output = root / (side + ".json")
            subprocess.run([
                exe, "-IB", "-X", "utf8", Path(__file__).resolve(), "--child", side, "--worker", worker,
                "--worker-sha256", args.worker_sha256, "--output", output,
            ], cwd=path, check=True, timeout=120)
            observed = json.loads(output.read_bytes())
            payload[side] = observed["imports"]
            payload[side + "_aliases"] = observed["aliases"]
    differences = dict(compare(payload["native"], payload["loader"]))
    for path, shared in payload["native_aliases"].items():
        if payload["loader_aliases"][path] != shared:
            differences[path] = "re-export identity"
    payload["differences"] = differences
    args.output.write_text(json.dumps(payload), encoding="utf8")
    missing = [name for name, entry in payload["native"].items() if "error" in entry]
    methods = sum(len(entry.get("methods", {})) for entry in payload["native"].values())
    print(len(names), "imports,", len(missing), "absent upstream,", methods, "methods,",
          len(payload["native_aliases"]), "re-exports,", len(differences), "differences")
    if differences:
        raise SystemExit("plugin author interface mismatch")


if __name__ == "__main__":
    main()
