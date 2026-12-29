"""Publish complete private environments without modifying previously bound paths."""

import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import venv
from pathlib import Path

from sayu_build import ROOT
from sayu_build.artifacts import publish_bytes
from sayu_build.snapshot import safe_name


SDK_VERSION = "0.1.2"
STRUCTLOG_VERSION = "26.1.0"
_CURRENT = object()


def require_plugin_sdk(inputs):
    """Old bindings cannot supply the wire types of a newer worker."""
    pins = {}
    for line in inputs.decode().splitlines():
        name, sep, version = line.partition("==")
        if sep:
            key = re.sub(r"[-_.]+", "-", name.strip().lower())
            pins.setdefault(key, []).append(version.strip())
    if "gsuid-core" in pins:
        raise ValueError("gsuid_core cannot be installed in a plugin worker")
    if pins.get("gscore-sdk") != [SDK_VERSION]:
        raise ValueError(f"prepare the plugin with gscore-sdk=={SDK_VERSION} in its private lock")
    if pins.get("structlog") != [STRUCTLOG_VERSION]:
        raise ValueError(f"prepare the plugin with structlog=={STRUCTLOG_VERSION} in its private lock")


_LOCK_CHECK = """
import importlib.metadata as metadata
import json
from pathlib import Path
import sys

root, pins = json.load(sys.stdin)
root = Path(root).resolve()
if Path(sys.prefix).resolve() != root:
    raise SystemExit("selected interpreter is outside the private environment")
for name, expected in pins.items():
    dist = metadata.distribution(name)
    if (dist.version != expected or
            not Path(dist.locate_file("")).resolve().is_relative_to(root)):
        raise SystemExit(f"private package differs from lock: {name}")
"""


def verify_versions(exe, inputs):
    pins = {}
    for line in inputs.decode("utf-8").splitlines():
        name, equals, version = line.partition("==")
        if equals:
            pins[name.strip()] = version.strip()
    subprocess.run(
        [str(exe), "-IB", "-c", _LOCK_CHECK],
        input=json.dumps([str(exe.parent.parent), pins]),
        text=True,
        check=True,
    )


_WORKER_IMPORTS = """
import sys
sys.path.insert(0, sys.argv[1])
# Import the common worker modules without starting a generation or loading
# user code. The remaining imports are deferred until service installation,
# opening the asynchronous database and importing the first plugin.
import images, plugin_inbound, plugin_runtime, plugin_orm
from httpx2 import AsyncBaseTransport
from psutil import Process
import aiosqlite, greenlet
"""


def verify_environment(exe, inputs, *, worker=False):
    subprocess.run([str(exe), "-IB", "-m", "pip", "--isolated", "check"], check=True)
    # These upstream imports use APIs whose version constraints in wheel
    # metadata alone do not guarantee compatibility (notably PageSchema).
    probes = {
        "beautifulsoup4": (
            "from bs4 import BeautifulSoup, Tag\n"
            "assert isinstance(BeautifulSoup('<p>shared</p>', 'lxml').select_one('p'), Tag)"
        ),
        "fastapi": "from fastapi import APIRouter, Depends, FastAPI, Request",
        "fastapi-amis-admin": "from fastapi_amis_admin.amis.components import PageSchema",
        "gscore-sdk": (
            "from gscore_sdk import Context, Event, Message, Plugin, TypedConfig\n"
            "from gscore_sdk.runtime.in_process import InProcessBackend"
        ),
        "pydantic-ai-slim": "from pydantic_ai import RunContext",
        "httpx2": "from httpx2 import AsyncClient",
        "pytakumi": (
            "from pytakumi import Renderer, html_to_pic, text_to_pic, set_glyph_cache_max_bytes\n"
            "from pytakumi.markdown import markdown_to_html, wrap_markdown_html\n"
            "from markdown_it import MarkdownIt"
        ),
        "sqlmodel": "from sqlmodel import Field, col, select",
        "structlog": "from structlog.stdlib import BoundLogger",
    }
    packages = {
        row.partition("==")[0].lower().replace("_", "-")
        for row in inputs.decode().splitlines()
    }
    checks = [statement for package, statement in probes.items() if package in packages]
    if worker:
        checks.append(_WORKER_IMPORTS)
    if checks:
        # Windows' DLL loader needs the extended path in deeply nested venvs.
        # Keep the normal path for venv and pip, which also parse file URLs.
        executable = str(exe)
        if os.name == "nt" and not executable.startswith("\\\\?\\"):
            name = "UNC\\" + executable[2:] if executable.startswith("\\\\") else executable
            executable = "\\\\?\\" + name
        command = [executable, "-IB", "-c", "\n".join(checks)]
        if worker:
            command.append(str(ROOT / "worker"))
        subprocess.run(command, check=True)


def python_path(env):
    return env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def selected(directory, requirements, *, record=_CURRENT):
    """Only an unbound profile may consult the mutable environment pointer."""
    stale = f"Run prepare.py for {directory.name}"
    if record is _CURRENT:
        pointer = directory / "environment.json"
        try:
            record = json.loads(pointer.read_bytes())
        except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
            raise RuntimeError(stale) from None
    if not isinstance(record, dict) or not isinstance(record.get("environment"), str):
        raise RuntimeError(stale)
    name = record["environment"]
    if "/" in name or not safe_name(name) or not name.startswith("env-"):
        raise ValueError("Invalid private environment name")
    env = directory / name
    if env.resolve() != directory.resolve() / name:
        raise ValueError("Redirected private environment")
    exe = python_path(env)
    private_lock = env / "requirements.txt"
    if os.name == "nt" and any(p.resolve() != p.absolute() for p in (exe, private_lock)):
        raise ValueError("Redirected private interpreter or requirements")
    if (
        record.get("requirements") != hashlib.sha256(requirements).hexdigest()
        or not exe.is_file()
        or not private_lock.is_file()
        or private_lock.read_bytes() != requirements
    ):
        raise RuntimeError(stale)
    verify_versions(exe, requirements)
    return exe, record


def prepare_environment(directory, requirements, *, worker=False):
    exe, _ = prepare_binding(directory, requirements.read_bytes(), worker=worker)
    return exe


def prepare_binding(directory, inputs, *, worker, stage=None, depot=None):
    """Bind the exact interpreter we checked, even if another prepare runs."""
    base = [str(Path(sys._base_executable).resolve()), sys.version]
    target = depot or directory
    if depot is not None and depot.resolve() != depot:
        raise ValueError("redirected environment depot")
    # Existing venvs embed absolute paths. Keep the old pointer available
    # for rollback, even after the first successful short-path rebuild.
    current = target if (target / "environment.json").exists() else directory
    try:
        exe, record = selected(current, inputs)
        if record.get("base") == base:
            verify_environment(exe, inputs, worker=worker)
            return exe, record
    except (RuntimeError, subprocess.CalledProcessError):
        pass
    except OSError as exc:
        if current == target or (
            exc.errno != errno.ENAMETOOLONG and getattr(exc, "winerror", None) != 206
        ):
            raise

    # Venv launchers embed absolute paths. Build at the final unique location
    # and only publish the selection once installation has succeeded.
    # During automatic setup, cached wheels can be shared by the selected
    # plugins, then discarded along with the private staging directory.
    cache = (stage or directory) / "wheel-cache"
    pending = stage / "creating.json" if stage is not None else None
    if depot is not None:
        depot.mkdir(exist_ok=True)
    env = Path(tempfile.mkdtemp(dir=target, prefix="env-"))
    exe = python_path(env)
    try:
        if pending is not None:
            marker = [directory.name, env.name]
            if depot is not None:
                marker.append("local")
            publish_bytes(pending, json.dumps(marker).encode())
        venv.EnvBuilder(with_pip=True).create(env)
        lock = env / "requirements.txt"
        lock.write_bytes(inputs)
        subprocess.run(
            [
                str(exe),
                "-IB",
                "-m",
                "pip",
                "--isolated",
                "--require-virtualenv",
                "install",
                "--index-url",
                "https://pypi.org/simple",
                "--disable-pip-version-check",
                "--only-binary=:all:",
                "--no-deps",
                "--no-compile",
                "--cache-dir",
                str(cache),
                "-r",
                str(lock),
            ],
            check=True,
            stderr=subprocess.PIPE if stage is not None else None,
        )
        verify_environment(exe, inputs, worker=worker)
        verify_versions(exe, inputs)
        record = {
            "environment": env.name,
            "requirements": hashlib.sha256(inputs).hexdigest(),
            "base": base,
        }
        publish_bytes(target / "environment.json", json.dumps(record).encode())
    except Exception:
        shutil.rmtree(env)
        raise
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
    return exe, record
