"""Stage a verified source archive and manage one private worker process."""

import asyncio
import hashlib
import json
import os
import shutil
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


async def spawn(exe, generation, data, *, parked=False):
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
    )
    process.recycle_marker = generation / (".recycle-" + tag)
    return process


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
