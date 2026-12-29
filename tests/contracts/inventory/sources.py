"""Read pinned Python declarations and guide imports without executing plugin code."""

import ast
from collections import defaultdict
import hashlib
from pathlib import Path
import re
import warnings

ROOT = Path(__file__).resolve().parents[3]
GUIDES = ("gscore-plugin-development", "gscore-ai-core-api")
INDEX = "e9e49d2d70292a8cc9fdf2ee5d1957a3b93a0f485ba3ba886efc9a37064abe5b"
_PUBLIC_PACKAGES = ("gsuid_core", "gscore_sdk")
_IMPORT = re.compile(
    r"^[ \t]*(?:from (?:gsuid_core|gscore_sdk)(?:\.\w+)* import[ \t]+(?:\([^)]+\)|[^#\n]+)"
    r"|import (?:gsuid_core|gscore_sdk)(?:\.\w+)*[^\n#]*)",
    re.MULTILINE,
)


def parse(path):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(path.read_bytes(), filename=path.name)


def import_examples(source):
    """Read just the import statements. Examples can contain incomplete bodies."""
    # The guides annotate individual imported names with parenthesized comments.
    source = re.sub(r"#[^\n]*", "", source)
    for match in _IMPORT.finditer(source):
        statement = ast.parse(match.group().strip()).body[0]
        for item in statement.names:
            name = item.name
            if isinstance(statement, ast.ImportFrom):
                name = f"{statement.module}.{name}"
            if name.partition(".")[0] in _PUBLIC_PACKAGES:
                yield name, source.count("\n", 0, match.start()) + 1


def documented_imports(root):
    folder = root / ".agents/skills"
    references = defaultdict(list)
    digest = hashlib.sha256()
    paths = [p for guide in GUIDES for p in sorted((folder / guide / "references").glob("*.md"))]
    paths.extend((root / "packages/gscore-sdk/README.md", root / "gsuid_core/webconsole/docs/03-plugins.md"))
    for path in paths:
        data = path.read_bytes().replace(b"\r\n", b"\n")
        relative = path.relative_to(root).as_posix()
        digest.update(relative.encode() + b"\0" + hashlib.sha256(data).digest())
        for name, line in import_examples(data.decode("utf8")):
            references[name].append(f"{relative}:{line}")
    if digest.hexdigest() != INDEX:
        raise ValueError("plugin author guides differ from the current GsCore pin")
    return references
