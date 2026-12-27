"""Compile the pinned framework translation data for offline workers."""

import ast
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import urlopen

from current_reference import COMMIT, REFERENCE

TREE = "4f0acae6e193092bb2831c1c5fa6e0e7a7d873eb"
BASE = f"https://raw.githubusercontent.com/Genshin-bots/gsuid_core/{COMMIT}/gsuid_core/"
LOCALE_DIGEST = "13863f4d74ccfce240883215eb3fd17e6edbe3cd4b2e2775d415ac82f3f587b0"
I18N_DIGEST = "2312f8bc8813b8edfbd8ab6ae4f6014863247929f337789ecf7574b9e06e420a"
MEMBER = "plugin_locales.json"


def _fetch(url):
    with urlopen(url, timeout=25) as response:
        return response.read(2_000_000)


def verified_locales(reference=REFERENCE, *, offline=False):
    if reference is not None and Path(reference).is_dir():
        root = Path(reference) / "gsuid_core"
        files = {
            p.relative_to(root).as_posix(): p.read_bytes()
            for p in (root / "locales").rglob("*.json")
        }
        source = (root / "i18n.py").read_bytes()
    else:
        if offline:
            raise FileNotFoundError("pinned framework locale source is missing")
        tree = json.loads(
            _fetch(
                f"https://api.github.com/repos/Genshin-bots/gsuid_core/git/trees/{TREE}?recursive=1"
            )
        )
        if tree["sha"] != TREE or tree["truncated"]:
            raise ValueError("unexpected locale tree")
        names = [
            "locales/" + entry["path"]
            for entry in tree["tree"]
            if entry["type"] == "blob"
        ]
        if not names or any(
            not re.fullmatch(r"locales/[a-z-]+/[a-z0-9_]+\.json", n) for n in names
        ):
            raise ValueError("unexpected locale path")
        with ThreadPoolExecutor(max_workers=8) as pool:
            files = dict(zip(names, pool.map(_fetch, [BASE + n for n in names])))
        source = _fetch(BASE + "i18n.py")
    digest = hashlib.sha256()
    catalogs = {}
    for name, raw in sorted(files.items()):
        digest.update(name.encode() + b"\0" + hashlib.sha256(raw).digest())
        catalog = catalogs.setdefault(Path(name).parent.name, {})
        catalog.update({k: v for k, v in json.loads(raw).items() if isinstance(v, str)})
    if (
        digest.hexdigest() != LOCALE_DIGEST
        or hashlib.sha256(source).hexdigest() != I18N_DIGEST
    ):
        raise ValueError("framework locale inputs differ from the pinned commit")
    # Read the native prefix vocabulary and its Unicode grammar as literals.
    # The framework's Python module is never imported into the worker.
    definitions = ast.parse(source).body
    emoji = next(
        ast.literal_eval(n.value)
        for n in definitions
        if isinstance(n, ast.AnnAssign)
        and isinstance(n.target, ast.Name)
        and n.target.id == "LOG_MODULE_EMOJI"
    )
    pattern = next(
        ast.literal_eval(n.value.args[0])
        for n in definitions
        if isinstance(n, ast.Assign)
        and isinstance(n.targets[0], ast.Name)
        and n.targets[0].id == "_LEADING_EMOJI_RE"
    )
    bundle = {"catalogs": catalogs, "emoji": emoji, "leading": pattern}
    return {
        MEMBER: json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).encode()
    }
