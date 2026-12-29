"""Hand-off between the AstrBot lifecycle and a separately mounted YGL generation."""

import errno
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


def windows_cache():
    """Keep rebuildable files out of the Launcher's deeply nested data tree."""
    if os.name != "nt":
        return None
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    if not base.is_absolute():
        raise OSError("invalid local application directory")
    root = base.resolve() / "YGL" / "Sayu"
    if root.resolve() != root:
        raise OSError("redirected Sayu cache")
    return root


def cache_key(data, name):
    profile = os.path.normcase(str(data.resolve() / "profiles" / name))
    return hashlib.sha256(profile.encode("utf-8", "surrogatepass")).hexdigest()[:24]


def environment_root(data, name, layout):
    if layout == "profile":
        return data / "profiles" / name
    if layout == "local":
        cache = windows_cache()
        if cache is not None:
            return cache / cache_key(data, name)
    raise ValueError("invalid private environment layout")


def native_path(path):
    """Use the extended form for Windows file I/O, including UNC paths."""
    name = str(path)
    if os.name != "nt" or name.startswith("\\\\?\\"):
        return name
    if name.startswith("\\\\"):
        return "\\\\?\\UNC\\" + name[2:]
    return "\\\\?\\" + name


def path_too_long(error):
    if error.errno == errno.ENAMETOOLONG or getattr(error, "winerror", None) == 206:
        return True
    # The Windows CRT can turn MAX_PATH into FileNotFoundError instead.
    if os.name != "nt" or error.errno != errno.ENOENT:
        return False
    for value in (error.filename, error.filename2):
        if value:
            path = os.path.abspath(os.fsdecode(value))
            units = len(path.encode("utf-16-le", "surrogatepass")) // 2
            if not path.startswith("\\\\?\\") and units >= 260:
                return True
    return False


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
        private = environment_root(data, name, item.get("layout", "profile")) / env
        exe = private / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        runtime = Path(native_path(data / "runtime"))
        worker = runtime / (item["worker"] + ".pyz")
        source = runtime / f"{package}-{item['snapshot']}.zip"
        lock = private / "requirements.txt"
        profile = data / "profiles" / name / "data"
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
