"""Identify explicit GsCore imports in the pinned plugin author guides."""

import ast
from collections import defaultdict
import hashlib
import re


GUIDES = ("gscore-plugin-development", "gscore-ai-core-api")
INDEX = "e15c5e7ef3376a943d8efa08f246c9c443cc679d1c5e17ea9825f7b9b5b2fa95"
_IMPORT = re.compile(
    r"^[ \t]*(?:from gsuid_core(?:\.\w+)* import[ \t]+(?:\([^)]+\)|[^#\n]+)"
    r"|import gsuid_core(?:\.\w+)*[^\n#]*)",
    re.MULTILINE,
)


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
            if name == "gsuid_core" or name.startswith("gsuid_core."):
                yield name, source.count("\n", 0, match.start()) + 1


def documented_imports(root):
    folder = root / ".agents/skills"
    references = defaultdict(list)
    digest = hashlib.sha256()
    for guide in GUIDES:
        for path in sorted((folder / guide / "references").glob("*.md")):
            data = path.read_bytes().replace(b"\r\n", b"\n")
            relative = path.relative_to(folder).as_posix()
            digest.update(relative.encode() + b"\0" + hashlib.sha256(data).digest())
            for name, line in import_examples(data.decode("utf8")):
                references[name].append(f"{relative}:{line}")
    if digest.hexdigest() != INDEX:
        raise ValueError("plugin author guides differ from the current GsCore pin")
    return references
