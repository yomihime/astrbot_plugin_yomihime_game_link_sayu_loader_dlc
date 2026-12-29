"""One private computation process when this source generation uses to_process."""

import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import inspect
from itertools import count
import os
from pathlib import Path
import subprocess
import sys
from threading import Lock

from plugin_pool_protocol import ERRORS, frame, pack, receive, unpack
from port_errors import Unsupported


_active = None
_EXECUTE = "import sys;sys.path.insert(0,sys.argv[1]);from plugin_pool_child import serve;serve()"
_UNAVAILABLE = "private computation helper unavailable"


def _snapshot(source, owner, candidates=None):
    from plugin_meta import PackageLayout

    path = PackageLayout(source, owner).resolve_plugin_path(owner)
    if not path or candidates == ():
        return {}
    files = {}
    needed = False
    pending = [path]
    deferred = []
    names = None if candidates is None else frozenset(candidates)
    while pending:
        file = pending.pop()
        if file.resolve() != file:
            continue
        if file.is_dir():
            with os.scandir(file) as entries:
                for entry in entries:
                    if entry.name.startswith(".") or entry.name == "__pycache__":
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
                    elif entry.name.endswith(".py"):
                        # The build index can only defer work. A real import
                        # still requires a full checked snapshot, including
                        # modules that declare functions without decorators.
                        if needed or names is None or entry.name in names:
                            pending.append(Path(entry.path))
                        else:
                            deferred.append(Path(entry.path))
            continue
        if file.suffix != ".py" or not file.is_file():
            continue
        stat = file.stat()
        if stat.st_nlink != 1 or stat.st_size > 256 * 1024:
            continue
        data = file.read_bytes()
        files[file] = sha256(data).hexdigest()
        if not needed and b"to_process" in data:
            try:
                nodes = ast.walk(ast.parse(data.decode("utf8").lstrip("\ufeff")))
                needed = any(
                    isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id == "to_process"
                    or isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load) and node.attr == "to_process"
                    or isinstance(node, ast.alias) and node.name == "to_process"
                    for node in nodes
                )
                if needed:
                    pending.extend(deferred)
                    deferred.clear()
            except (UnicodeError, SyntaxError, RecursionError):
                continue
    return files if needed else {}


class _Helper:
    def __init__(self, archive, files):
        self.files = files
        self.lock = Lock()
        self.seq = count()
        self.stopped = False
        self.queue = ThreadPoolExecutor(max_workers=1)
        # Bypass the Windows venv redirector so kill/wait own the actual PID.
        # No site, user startup, plugin path, environment grants or descriptors.
        exe = sys._base_executable if os.name == "nt" else sys.executable
        self.process = subprocess.Popen(
            [exe, "-ISB", "-c", _EXECUTE, str(archive)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=archive.parent, close_fds=True,
            env={k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "LANG"}},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            self._send(frame(sorted(set(files.values()))))
        except BaseException:
            self.stop()
            raise

    def _send(self, payload):
        self.process.stdin.write(payload)
        self.process.stdin.flush()

    def stop(self):
        if self.stopped:
            return
        self.stopped = True
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()
        self.queue.shutdown(wait=True, cancel_futures=True)
        self.process.stdin.close()
        self.process.stdout.close()

    def _source(self, func, wrapper):
        if (not inspect.isfunction(func) or not func.__name__.isidentifier()
                or func.__qualname__ != func.__name__ or func.__closure__):
            raise Unsupported("process functions must be importable plugin declarations")
        module = sys.modules.get(func.__module__)
        if module is None or func.__globals__ is not vars(module):
            raise Unsupported("process function is no longer imported")
        public = vars(module).get(func.__name__)
        path = Path(func.__code__.co_filename)
        if ((public is not func and public is not wrapper)
                or path not in self.files or str(path) != vars(module).get("__file__")
                or path.resolve() != path or path.stat().st_nlink != 1):
            raise Unsupported("process function outside the active plugin")
        raw = path.read_bytes()
        if sha256(raw).hexdigest() != self.files[path]:
            raise Unsupported("process function source has changed")
        return raw.decode("utf8")

    async def call(self, func, wrapper, args, kwargs):
        if self.stopped:
            raise RuntimeError("cannot schedule new futures after shutdown")
        key = next(self.seq)
        try:
            source = self._source(func, wrapper)
            request = frame(key, source, func.__name__, func.__code__.co_firstlineno, pack((args, kwargs)))
        except (OSError, UnicodeError) as exc:
            raise Unsupported("unavailable process function source") from exc
        cancelled = sent = False

        def invoke():
            nonlocal sent
            try:
                with self.lock:
                    if self.stopped or cancelled:
                        raise Unsupported(_UNAVAILABLE)
                    self._send(request)
                    sent = True
                number, status, value = receive(self.process.stdout)
                if number != key:
                    raise Unsupported(_UNAVAILABLE)
                return status, value
            except (EOFError, OSError, ValueError, TypeError, RecursionError) as exc:
                raise Unsupported(_UNAVAILABLE) from exc

        result = asyncio.wrap_future(self.queue.submit(invoke))
        try:
            status, value = await asyncio.wait_for(asyncio.shield(result), 20)
        except (asyncio.CancelledError, TimeoutError):
            with self.lock:
                cancelled = True
                if sent and not self.stopped and not result.done():
                    try:
                        self._send(frame(key))
                    except (OSError, ValueError):
                        pass
            if not sent:
                result.cancel()
            elif not result.done():
                try:
                    await asyncio.wait_for(asyncio.shield(result), 1)
                except (TimeoutError, asyncio.CancelledError):
                    self.stop()
                except Unsupported:
                    pass
            raise
        if status == "ok":
            return unpack(value)
        if status in ERRORS:
            details = unpack(value)
            if type(details) is tuple:
                raise ERRORS[status](*details)
        raise Unsupported("process function exceeds the pure computation contract")


def active_helper():
    return _active


@contextmanager
def activate_process_pool(archive, source, package, *, candidates=None):
    """Enter only before the worker's general subprocess denial is installed."""
    global _active
    if _active is not None:
        raise Unsupported("computation helper already active")
    helper = None
    try:
        if Path(__file__).parent == archive and archive.is_file():
            files = _snapshot(source, package, candidates)
            if files:
                helper = _Helper(archive, files)
    except (OSError, Unsupported):
        # No exception to worker policy. Unavailable calls fail explicitly.
        pass
    _active = helper
    try:
        yield helper
    finally:
        _active = None
        if helper:
            helper.stop()
