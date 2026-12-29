"""Stage a verified source archive and manage one private worker process."""

import asyncio
import base64
import hashlib
import json
import os
import shutil
import socket
import zipfile
from pathlib import Path, PurePosixPath


MAX_REPLY = 6 * 1024 * 1024


def stage(binding, target):
    exe, worker, worker_hash, source, source_hash, _data = binding
    if not Path(exe).is_file():
        raise FileNotFoundError("private interpreter unavailable")
    local = target / "worker.pyz"
    shutil.copyfile(worker, local)
    with local.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != worker_hash:
            raise ValueError("worker digest changed")
    with Path(source).open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != source_hash:
            raise ValueError("upstream source archive digest changed")
        stream.seek(0)
        root = target / "source"
        with zipfile.ZipFile(stream) as bundle:
            for member in bundle.infolist():
                path = PurePosixPath(member.filename)
                if (
                    path.is_absolute()
                    or ".." in path.parts
                    or any(char in member.filename for char in ("\\", ":"))
                ):
                    raise ValueError("invalid source path")
                bundle.extract(member, root)


async def finish_cleanup(awaitable):
    """Repeated cancellations must not detach an already committed cleanup."""
    task = asyncio.ensure_future(awaitable)
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
    result = task.result()
    if cancelled is not None:
        raise cancelled
    return result


async def cleanup_generation(folder):
    """Wait for private source removal without blocking unrelated host commands."""
    await finish_cleanup(asyncio.to_thread(folder.cleanup))


def launch_interpreter(exe, env):
    """Own the actual CPython process even when the path names a venv launcher."""
    if os.name == "nt":
        executable = Path(exe).absolute()
        config = executable.parent.parent / "pyvenv.cfg"
        if executable.parent.name.casefold() == "scripts" and config.is_file():
            # Windows venv's python.exe normally redirects to a second process.
            # Launch the configured base interpreter with the same CPython venv
            # marker so the pipe, PID, and forced retirement have one owner.
            settings = dict(
                (key.strip().casefold(), value.strip())
                for line in config.read_text(encoding="utf-8").splitlines()
                for key, sep, value in [line.partition("=")]
                if sep
            )
            base = Path(settings["home"]) / executable.name
            if not base.is_absolute() or not base.is_file():
                raise FileNotFoundError("private base interpreter unavailable")
            env["__PYVENV_LAUNCHER__"] = str(executable)
            exe = str(base)
    return exe


async def spawn(exe, generation, data, *, parked=False, notifications=None):
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in {"SYSTEMROOT", "WINDIR", "LANG"}
    }
    work = str(generation)
    env.update(TMP=work, TEMP=work, TMPDIR=work)
    tag = os.urandom(16).hex()
    env["SAYU_GENERATION"] = tag
    if parked:
        env["SAYU_WAIT_FOR_ACTIVATION"] = "1"
    exe = launch_interpreter(exe, env)
    parent = peer = process = None
    descriptors = {}
    if notifications is not None:
        parent, peer = socket.socketpair()
        if os.name == "nt":
            env["SAYU_NOTIFICATION_SOCKET"] = "share"
        else:
            descriptors["pass_fds"] = (peer.fileno(),)
            env["SAYU_NOTIFICATION_SOCKET"] = str(peer.fileno())
    try:
        process = await asyncio.create_subprocess_exec(
            exe,
            "-I",
            "-B",
            generation / "worker.pyz",
            generation / "source",
            data,
            cwd=work,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            **descriptors,
        )
        process.recycle_marker = generation / (".recycle-" + tag)
        if notifications is not None:
            # RPC on stdin may be waiting for the result of the very same
            # handler. Use a private, already connected full-duplex descriptor.
            from .notifications import NotificationSession

            if os.name == "nt":
                process.stdin.write(base64.b64encode(peer.share(process.pid)) + b"\n")
                await process.stdin.drain()
            reader, writer = await asyncio.open_connection(sock=parent)
            parent = None
            process.notifications = NotificationSession(
                reader, writer, lambda: notifications(process)
            )
        return process
    except BaseException:
        if process is not None:
            await finish_cleanup(close_worker(process, abort=True))
        raise
    finally:
        if peer is not None:
            peer.close()
        if parent is not None:
            parent.close()


async def read_frame(process):
    size = int.from_bytes(await process.stdout.readexactly(4), "big")
    if not 0 < size <= MAX_REPLY:
        raise ValueError("invalid worker response size")
    reply = json.loads(await process.stdout.readexactly(size))
    if not isinstance(reply, dict):
        raise ValueError("invalid worker response")
    return reply


async def _kill_and_reap(process):
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    while await process.stdout.read(65536):
        pass
    await process.wait()


async def close_worker(process, *, abort=False):
    process.stdin.close()
    session = getattr(process, "notifications", None)
    if session is not None:
        try:
            await finish_cleanup(session.close())
        except BaseException:
            await finish_cleanup(_kill_and_reap(process))
            raise
    if not abort:
        try:
            async with asyncio.timeout(5):
                await process.wait()
                if process.returncode:
                    raise RuntimeError("worker shutdown failed")
                return
        except asyncio.CancelledError:
            # Core's remaining stop budget may expire before our local timeout.
            await finish_cleanup(_kill_and_reap(process))
            raise
        except TimeoutError:
            pass
    await finish_cleanup(_kill_and_reap(process))
    if not abort:
        raise TimeoutError("worker did not finish its shutdown hooks")
