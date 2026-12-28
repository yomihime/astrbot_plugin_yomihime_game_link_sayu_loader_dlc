"""Compare pinned type and endpoint declarations through native and archive imports."""

import ast
import hashlib
import importlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
from types import ModuleType
import typing
from unittest.mock import patch
import zipfile

from contracts.support.reference import COMMIT as REFERENCE_COMMIT, REFERENCE
from contracts.support.native_contract import ROOT


MODULES = ("base_request", "account_request", "bbs_request", "sign_request", "request")


def declared_imports(directory):
    imports = {}
    for module in MODULES:
        source = directory / (module + ".py")
        imports[module] = {
            alias.asname or alias.name: [node.module, alias.name]
            for node in ast.parse(source.read_bytes()).body
            if isinstance(node, ast.ImportFrom)
            and node.level == 1
            and node.module in ("api", "models")
            for alias in node.names
        }
    return imports


def model_sources(directory):
    return {
        path.name: path.read_bytes().replace(b"\r\n", b"\n")
        for path in sorted(directory.glob("*.py"))
    }


def model_samples(files):
    """Class, field and package alias declarations compared by mys_models_contract."""
    prefix = "utils.api.mys.models."
    for filename, source in files.items():
        module = Path(filename).stem
        for node in ast.parse(source).body:
            if module == "__init__" and isinstance(node, ast.Assign):
                if any(
                    isinstance(target, ast.Name) and target.id == "__all__"
                    for target in node.targets
                ):
                    yield from (prefix + name for name in ast.literal_eval(node.value))
            elif not module.startswith("_") and isinstance(node, ast.ClassDef):
                name = prefix + module + "." + node.name
                yield name
                for field in node.body:
                    if isinstance(field, ast.AnnAssign) and isinstance(
                        field.target, ast.Name
                    ):
                        yield name + "." + field.target.id


PREFIX = "gsuid_core.utils.api.mys"
ENDPOINT_SHA256 = "b6f646873c79ba4987b8e9fba4ef6ae4be7310e194a67c1beb7e6e6ec99a85cc"


def add_namespace(name):
    module = ModuleType(name)
    module.__path__ = []
    sys.modules[name] = module
    parent, _, child = name.rpartition(".")
    if parent:
        setattr(sys.modules[parent], child, module)
    return module


def inspect_models(modules):
    base = importlib.import_module(PREFIX + ".models")
    output = {}
    for module in modules:
        if module.startswith("_"):
            continue
        source = importlib.import_module(base.__name__ + "." + module)
        for name, model in vars(source).items():
            if typing.is_typeddict(model) and model.__module__ == source.__name__:
                # TypedDict is a callable in plugin code. Required/optional fields
                # describe its static contract; at runtime it constructs a dict.
                values = {field: index for index, field in enumerate(model.__annotations__)}
                specimen = model(**values)
                assert type(specimen) is dict and specimen == values
                output[module + "." + name] = {
                    "class": model.__name__,
                    "empty_value": model(),
                    "sample_value": specimen,
                    "runtime_type": type(specimen).__qualname__,
                    "fields": [
                        (key, str(value))
                        for key, value in typing.get_type_hints(
                            model, include_extras=True
                        ).items()
                    ],
                    "required": sorted(model.__required_keys__),
                    "optional": sorted(model.__optional_keys__),
                    "total": model.__total__,
                }
    exports = [
        (name, getattr(base, name).__module__, getattr(base, name).__name__)
        for name in base.__all__
    ]
    return output, exports


def check(reference, *, worker=None, worker_sha256=None):
    from sayu_build.bundle import MYS_SCHEMA, verify_models

    if (worker is None) != (worker_sha256 is None):
        raise ValueError("provide both the frozen worker and its SHA-256")
    native_dir = reference / "gsuid_core/utils/api/mys"
    vendored = ROOT / "worker/plugin_mys_schema/models"
    files = model_sources(native_dir / "models")
    product = model_sources(vendored)
    verify_models(files)
    verify_models(product)
    if product != files:
        raise AssertionError("schema sources differ")
    endpoint_source = (vendored.parent / "api.py").read_bytes().replace(b"\r\n", b"\n")
    assert hashlib.sha256(endpoint_source).hexdigest() == ENDPOINT_SHA256
    assert endpoint_source == (native_dir / "api.py").read_bytes().replace(
        b"\r\n", b"\n"
    )
    modules = [Path(name).stem for name in files]
    parent_ast = ast.parse((native_dir / "__init__.py").read_bytes())
    parent_names = [
        n.name
        for stmt in parent_ast.body
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "models"
        for n in stmt.names
    ]
    with tempfile.TemporaryDirectory(prefix="mys-schema-") as tmp:
        archive = Path(tmp) / "worker.pyz"
        if worker is None:
            from build_local import worker_archive

            archive.write_bytes(worker_archive({"package": "models_probe", "prefix": "mp"}, offline=True))
        else:
            shutil.copyfile(worker, archive)
            with archive.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != worker_sha256:
                    raise ValueError("frozen worker digest mismatch")
            with zipfile.ZipFile(archive) as sealed:
                prefix = "plugin_mys_schema/models/"
                declarations = {
                    name.removeprefix(prefix): sealed.read(name).replace(b"\r\n", b"\n")
                    for name in sealed.namelist() if name.startswith(prefix)
                }
                assert declarations == files
                sealed_api = sealed.read("plugin_mys_schema/api.py")
                assert sealed_api.replace(b"\r\n", b"\n") == endpoint_source
        outputs = []
        endpoints = []
        for run in ("native", "worker"):
            with (
                patch.dict(sys.modules),
                patch.object(sys, "path", [str(archive), *sys.path]),
            ):
                for name in (
                    "gsuid_core",
                    "gsuid_core.utils",
                    "gsuid_core.utils.api",
                    "gsuid_core.utils.database",
                    "gsuid_core.utils.database.models",
                ):
                    add_namespace(name)
                if run == "native":
                    parent = add_namespace(PREFIX)
                    parent.__path__.append(str(native_dir))
                else:
                    from plugin_mys import install_mys

                    sys.modules["gsuid_core.utils.api"].__path__.append(
                        str(archive / "plugin_public_ports")
                    )
                    add_namespace("gsuid_core.utils.plugins_config")
                    config = add_namespace("gsuid_core.utils.plugins_config.gs_config")
                    config.core_plugins_config = object()
                    install_mys(add_namespace)
                    parent = sys.modules[PREFIX]
                    legacy = importlib.import_module("gsuid_core.utils.api.mys_api")
                    assert str(archive) in legacy.__file__
                    assert legacy.gsconfig is config.core_plugins_config
                    if any(
                        getattr(parent, name) is not getattr(parent.models, name)
                        for name in parent_names
                    ):
                        raise AssertionError("parent package re-exports differ")
                    if str(archive) not in parent.models.__file__:
                        raise AssertionError("schema did not load from worker archive")
                api = importlib.import_module(PREFIX + ".api")
                assert parent.api is api and api.ApiEndpoint.__module__ == api.__name__
                if run == "worker":
                    assert str(archive) in api.__file__
                observations = {}
                for name, value in vars(api).items():
                    if not name.isupper():
                        continue
                    if isinstance(value, str):
                        observations[name] = value
                        continue
                    assert isinstance(value, api.ApiEndpoint)
                    regions = []
                    for overseas in (False, True):
                        try:
                            regions.append(value.get(overseas))
                        except ValueError as exc:
                            regions.append(("ValueError", str(exc)))
                    observations[name] = (
                        value.name,
                        value.has_cn,
                        value.has_os,
                        str(value),
                        regions,
                    )
                endpoints.append(observations)
                outputs.append(inspect_models(modules))
        if outputs[0] != outputs[1]:
            raise AssertionError("TypedDict metadata or package export mismatch")
        assert endpoints[0] == endpoints[1]
    fields, exports = outputs[0]
    observed = {name for name, _, _ in exports}
    for name, row in fields.items():
        observed.add(name)
        observed.update(f"{name}.{field}" for field, _ in row["fields"])
    assert set(model_samples(files)) <= {"utils.api.mys.models." + name for name in observed}
    return {
        "reference": REFERENCE_COMMIT,
        "frozen_worker_sha256": worker_sha256,
        "tree_sha256": MYS_SCHEMA,
        "modules": len(files),
        "type_names": len(fields),
        "annotated_fields": sum(len(row["fields"]) for row in fields.values()),
        "export_count": len(exports),
        "endpoint_module_constants": len(endpoints[0]),
        "parent_exports": parent_names,
    }


def run_case(parser):
    parser.add_argument(
        "--reference", type=Path, default=REFERENCE
    )
    parser.paths("output", "worker", required=False)
    parser.add_argument("--worker-sha256")
    args = parser.parse_args()
    result = json.dumps(
        check(args.reference, worker=args.worker, worker_sha256=args.worker_sha256),
        indent=2,
    )
    if args.output:
        args.output.write_text(result + "\n", encoding="utf8")
    print(result)
