"""Run verified setup inputs outside AstrBot, before the YGL connect handshake."""

import asyncio
from contextlib import contextmanager, nullcontext
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from zipfile import ZipFile

from .packages.sayu_loader.sayu import activation
from .packages.sayu_loader.sayu.process import finish_cleanup, launch_interpreter

MESSAGES = {
    "integrity": "安装文件校验失败，请重新安装完整插件。",
    "busy": "另一个实例正在准备相同的数据目录。",
    "python": "请核对解释器路径，使用带 venv 和 ensurepip 的完整 Python 3.12。",
    "config": "请检查插件列表，名称必须有效且不重复。",
    "plugin": "请检查 plugins 目录内同名的 .py 文件或源码目录。",
    "sample": "获取固定游戏插件失败，请检查 GitHub 访问和源码摘要。",
    "reference": "获取固定构建资源失败，请检查 GitHub 访问和源码摘要。",
    "requirements": "依赖列表需要完整且固定的版本，不能包含安装选项。",
    "environment": "创建独立环境失败，请检查 PyPI 访问、依赖版本和 Python 环境。",
    "worker": "生成插件进程失败，请核对安装包和 Python 版本。",
    "storage": "请检查插件数据目录和当前用户本地缓存目录的权限与可用空间。",
    "path": "文件路径过长，请缩短 AstrBot 安装路径或插件目录名。Windows 也可启用长路径支持。",
    "timeout": "准备超时，请检查下载连接。",
}


class SetupError(RuntimeError):
    pass


def _read(directory, name):
    path = directory / name
    if not path.is_relative_to(directory) or path.resolve(strict=True) != path:
        raise ValueError("redirected package input")
    return path.read_bytes()


def stage_inputs(root, stage):
    """Verify the same inputs in AstrBot's source and release installations."""
    raw = _read(root, "release.json")
    release = json.loads(raw)
    contents = {}
    inventory = hashlib.sha256()
    for row in release["files"]:
        name, size, expected = row["path"], row["size"], row["sha256"]
        blob = _read(root, name)
        if name in contents or len(blob) != size or hashlib.sha256(blob).hexdigest() != expected:
            raise ValueError("package input changed")
        inventory.update(f"{name}\0{size}\0{expected}\n".encode())
        contents[name] = blob
    if inventory.hexdigest() != release["payload_digest"]:
        raise ValueError("inconsistent package inventory")

    lock = contents["worker.lock"]
    inputs = json.loads(lock)
    packed = contents.get("worker-sources.zip")
    with ZipFile(BytesIO(packed)) if packed is not None else nullcontext() as source:
        if source and sorted(source.namelist()) != sorted(inputs):
            raise ValueError("unexpected worker input")
        for name, expected in inputs.items():
            dest = stage / name
            if (
                not dest.is_relative_to(stage)
                or dest.resolve() != dest
                or "\\" in name
                or ":" in name
            ):
                raise ValueError("invalid staging path")
            data = source.read(name) if source else _read(root, name)
            if hashlib.sha256(data).hexdigest() != expected:
                raise ValueError("worker input changed")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
    return hashlib.sha256(raw).hexdigest(), hashlib.sha256(lock).hexdigest()


@contextmanager
def _exclusive(data):
    # OS locks are released on a crash. Never reclaim another install by age.
    with (data / ".prepare.lock").open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SetupError("busy") from exc
        yield


@contextmanager
def _own_tree(process):
    """Keep setup and its pip/venv descendants under one cancellation boundary."""
    job = None
    try:
        if os.name == "nt":
            import ctypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateJobObjectW.restype = ctypes.c_void_p
            job = ctypes.c_void_p(kernel.CreateJobObjectW(None, None))
            if not job or not kernel.AssignProcessToJobObject(
                job, ctypes.c_void_p(int(process._handle))
            ):
                raise SetupError("python") from ctypes.WinError(ctypes.get_last_error())
        # The helper cannot launch children until assignment has succeeded.
        process.stdin.write(b"1")
        process.stdin.close()
        yield
    finally:
        if job:
            kernel.TerminateJobObject(job, 1)
            kernel.CloseHandle(job)
        elif os.name != "nt" and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process.poll() is None:
            process.kill()
        process.wait()


def _launch(stage, python, cancelled):
    keep = {
        "SYSTEMROOT",
        "WINDIR",
        "PATH",
        "PATHEXT",
        "COMSPEC",
        "LANG",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    }
    env = {key: value for key, value in os.environ.items() if key.upper() in keep}
    env.update(
        dict.fromkeys(
            (
                "HOME",
                "USERPROFILE",
                "APPDATA",
                "LOCALAPPDATA",
                "XDG_CACHE_HOME",
                "TEMP",
                "TMP",
                "TMPDIR",
            ),
            str(stage),
        )
    )
    if cancelled.is_set():
        raise asyncio.CancelledError
    if not python.is_absolute() or not python.is_file():
        raise SetupError("python")
    python = launch_interpreter(str(python), env)
    with subprocess.Popen(
        [python, "-IB", "-X", "utf8", str(stage / "scripts/provision.py")],
        cwd=stage,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=os.name != "nt",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as process:
        with _own_tree(process):
            deadline = time.monotonic() + 1200
            while process.poll() is None:
                if cancelled.wait(0.2):
                    raise asyncio.CancelledError
                if time.monotonic() >= deadline:
                    raise SetupError("timeout")
        if process.returncode:
            marker = stage / "progress"
            phase = marker.read_text("ascii") if marker.is_file() else "python"
            raise SetupError(phase if phase in MESSAGES else "python")


def _discard_pending(data, stage):
    """A forced stop can interrupt venv or pip before their own cleanup."""
    marker = stage / "creating.json"
    if not marker.is_file():
        return
    info = json.loads(marker.read_bytes())
    if (
        not isinstance(info, list)
        or len(info) not in (2, 3)
        or not all(isinstance(field, str) for field in info)
        or not info[0].isidentifier()
        or not re.fullmatch(r"env-[a-z0-9_-]+", info[1])
    ):
        return
    name, env = info[:2]
    directory = activation.environment_root(data, name, info[2] if len(info) == 3 else "profile")
    target = directory / env
    if target.resolve() != target or not target.is_dir():
        return
    selected = directory / "environment.json"
    if selected.exists() and json.loads(selected.read_bytes())["environment"] == env:
        return
    # Windows may briefly hold a wheel open after terminating its process tree.
    for delay in (0.05, 0.15, 0.4, 0.8, None):
        try:
            shutil.rmtree(target)
            return
        except OSError as exc:
            if delay is None or getattr(exc, "winerror", None) not in (5, 32, 145):
                raise
            time.sleep(delay)


def _provision(root, data, stage, config, cancelled):
    try:
        release, identity = stage_inputs(root, stage)
    except Exception as exc:
        if isinstance(exc, OSError) and activation.path_too_long(exc):
            raise SetupError("path") from exc
        raise SetupError("integrity") from exc
    for name in ("plugins", "profiles", "runtime"):
        path = data / name
        path.mkdir(exist_ok=True)
        if path.resolve() != path:
            raise SetupError("storage")
    if config is None or type(config.get("allow_network")) is not bool:
        raise SetupError("config")
    request = {
        "data": str(data),
        "identity": identity,
        "plugins": config.get("plugins"),
        "offline": not config["allow_network"],
    }
    (stage / "request.json").write_text(json.dumps(request), encoding="ascii")
    try:
        _launch(stage, Path(config.get("python") or sys.executable), cancelled)
    finally:
        _discard_pending(data, stage)
    return release, json.loads((stage / "ready.json").read_bytes())


def _prepare(root, data, config, owner, cancelled):
    try:
        with _exclusive(data):
            activation.active_file(data).unlink(missing_ok=True)
            cache = activation.windows_cache()
            if cache is not None:
                cache.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="setup-", dir=cache or data) as tmp:
                release, entries = _provision(root, data, Path(tmp), config, cancelled)
            if cancelled.is_set():
                raise asyncio.CancelledError
            if activation.release_id(root) != release:
                raise SetupError("integrity")
            activation.publish(data, release, owner, entries)
    except OSError as exc:
        raise SetupError("path" if activation.path_too_long(exc) else "storage") from exc


async def prepare(root, config, owner):
    data = activation.data_root()
    cancelled = threading.Event()
    job = asyncio.create_task(asyncio.to_thread(_prepare, root, data, config, owner, cancelled))
    try:
        await asyncio.shield(job)
    except asyncio.CancelledError:
        cancelled.set()
        try:
            await finish_cleanup(job)
        finally:
            activation.retire(data, owner)
        raise
    return data
