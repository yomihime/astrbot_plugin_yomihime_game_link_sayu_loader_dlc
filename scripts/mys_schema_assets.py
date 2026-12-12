"""Identify the complete pinned MysApi result model tree before packaging it."""

import ast
import hashlib
from pathlib import Path


MODEL_DIR = Path(__file__).resolve().parents[1] / "worker/plugin_mys_schema/models"
SCHEMA = "c2f982ed824d5b4660743e9963c8683401b23c1bd9ed9b4fce702af414f9d6e7"


def schema_files(directory):
    files = {
        path.name: path.read_bytes().replace(b"\r\n", b"\n")
        for path in sorted(directory.glob("*.py"))
    }
    manifest = "".join(
        f"{name} {hashlib.sha256(raw).hexdigest()}\n" for name, raw in files.items()
    )
    if hashlib.sha256(manifest.encode()).hexdigest() != SCHEMA:
        raise ValueError("MysApi result model declarations differ from the pinned tree")
    return files


def model_samples():
    """Class, field and package alias declarations compared by mys_models_contract."""
    prefix = "utils.api.mys.models."
    for filename, source in schema_files(MODEL_DIR).items():
        module = Path(filename).stem
        for node in ast.parse(source).body:
            if module == "__init__" and isinstance(node, ast.Assign):
                if any(isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets):
                    yield from (prefix + name for name in ast.literal_eval(node.value))
            elif not module.startswith("_") and isinstance(node, ast.ClassDef):
                name = prefix + module + "." + node.name
                yield name
                for field in node.body:
                    if isinstance(field, ast.AnnAssign) and isinstance(field.target, ast.Name):
                        yield name + "." + field.target.id
