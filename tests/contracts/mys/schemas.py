"""Read complete native and vendored MysApi model declarations for comparison."""

import ast
from pathlib import Path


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
