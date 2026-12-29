"""Hand-off between the AstrBot lifecycle and a separately mounted YGL generation."""

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

PLUGIN_NAME = "astrbot_plugin_yomihime_game_link_sayu_loader_dlc"
_DIGEST = re.compile("[0-9a-f]{64}")


def data_root():
    from astrbot.api.star import StarTools

    return StarTools.get_data_dir(PLUGIN_NAME)


def native_path(path):
    """Use the extended Windows form for nested venv DLLs, including UNC paths."""
    name = str(path)
    if os.name != "nt" or name.startswith("\\\\?\\"):
        return name
    if name.startswith("\\\\"):
        return "\\\\?\\UNC\\" + name[2:]
    return "\\\\?\\" + name


def release_id(root):
    return hashlib.sha256((root / "release.json").read_bytes()).hexdigest()


def active_file(data):
    # A new AstrBot process cannot adopt a previous process's live selection.
    return data / f"active-{os.getpid()}.json"


def publish(data, release, owner, entries):
    record = {"release": release, "owner": owner, "plugins": entries}
    with tempfile.NamedTemporaryFile(dir=data, delete=False) as stream:
        path = Path(stream.name)
        stream.write(json.dumps(record).encode())
    try:
        path.replace(active_file(data))
    finally:
        path.unlink(missing_ok=True)


def retire(data, owner):
    path = active_file(data)
    if path.exists() and json.loads(path.read_bytes())["owner"] == owner:
        path.unlink(missing_ok=True)


def bindings(data, release):
    """Resolve only managed paths. A receipt cannot specify a command or an executable."""
    record = json.loads(active_file(data).read_bytes())
    if record["release"] != release or not record["plugins"]:
        raise ValueError("inactive installation")
    workers = {}
    for name, item in record["plugins"].items():
        env, package = item["environment"], item["package"]
        if not (
            name.isidentifier()
            and package.isidentifier()
            and re.fullmatch(r"env-[a-z0-9_-]+", env)
            and all(_DIGEST.fullmatch(item[k]) for k in ("worker", "snapshot", "requirements"))
        ):
            raise ValueError("invalid worker binding")
        directory = data / "profiles" / name
        private = directory / env
        exe = private / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        worker = data / "runtime" / (item["worker"] + ".pyz")
        source = data / "runtime" / f"{package}-{item['snapshot']}.zip"
        lock = private / "requirements.txt"
        profile = directory / "data"
        if (
            any(p.resolve() != p for p in (private, exe, worker, source, lock, profile))
            or hashlib.sha256(lock.read_bytes()).hexdigest() != item["requirements"]
        ):
            raise ValueError("redirected or changed worker environment")
        workers[name] = (
            native_path(exe),
            str(worker),
            item["worker"],
            str(source),
            item["snapshot"],
            str(profile),
        )
    return workers
