"""Read Python declarations without importing the reference or any sample plugin."""

import ast
from pathlib import Path
import warnings

ROOT = Path(__file__).resolve().parents[2]


def parse(path):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(path.read_bytes(), filename=path.name)
