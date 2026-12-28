"""Check thread decorators and restricted process calls against the pinned pool."""

import argparse
import ast
import asyncio
from contextvars import ContextVar, copy_context
import hashlib
import importlib
import inspect
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
from types import ModuleType, SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from build_local import worker_archive  # noqa: E402
from contracts.support.reference import COMMIT as REFERENCE_COMMIT, REFERENCE  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402

POOL_DIGEST = "28488f42f26424e7b29039ae96bcf5bb2a652b9964125cdda3a6b51a35abaeb7"
SOURCE = ROOT / "tests/pool_fixture/ComputeProbe.py"


def native_pool(reference):
    raw = (reference / "gsuid_core/pool.py").read_bytes()
    if hashlib.sha256(raw).hexdigest() != POOL_DIGEST:
        raise ValueError("changed pool reference")
    # Exercise original decorators and _process_worker without starting a
    # native server, registering shutdown hooks or creating a pickle channel.
    body = []
    for node in ast.parse(raw).body:
        if isinstance(node, ast.Try) or getattr(node, "module", "") == "gsuid_core.i18n":
            continue
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "_process_executor":
            continue
        body.append(node)
    module = ModuleType("isolated_native_pool")
    module._process_executor = None
    exec(compile(ast.Module(body, []), "pool.py", "exec"), vars(module))
    return module


async def process_cases(worker, reference, abrupt):
    sys.path.insert(0, str(worker))
    from plugin_pool import activate_process_pool, install_pool
    from plugin_pool_process import _snapshot
    from port_errors import Unsupported
    from sayu_compat import package
    from worker_storage import install_offline_guard, install_write_guard

    source = Path.cwd() / "source"
    source.mkdir()
    package_dir = source / "PoolPlugin"
    nested = package_dir / "nested"
    nested.mkdir(parents=True)
    other = package_dir / "helpers.py"
    other.write_bytes(b"def square(x): return x*x")
    module = nested / "load.py"
    module.write_bytes(b"# to_process")
    candidates = (module.name,)
    assert not _snapshot(source, package_dir.name, candidates)
    module.write_bytes(b"from gsuid_core.pool import to_process as submit")
    files = _snapshot(source, package_dir.name, candidates)
    assert set(files) == {other, module} and files == _snapshot(source, package_dir.name)
    assert files[other] == hashlib.sha256(other.read_bytes()).hexdigest()
    path = source / SOURCE.name
    path.write_bytes(b"# to_process in comments must not start a helper\n")
    with activate_process_pool(worker, source, SOURCE.stem) as idle:
        assert idle is None
    path.write_bytes(SOURCE.read_bytes())
    sys.path.insert(0, str(source))
    install_offline_guard()
    with activate_process_pool(worker, source, SOURCE.stem, candidates=(path.name,)) as helper:
        assert helper is not None
        install_write_guard(source.parent, source.parent)
        package("gsuid_core")
        pool = install_pool(package)
        plugin = importlib.import_module(SOURCE.stem)
        process = pool.to_process
        identify = process(plugin.identity)
        pid = await identify()
        assert pid == helper.process.pid and pid != os.getpid()
        if abrupt:
            task = asyncio.create_task(process(plugin.busy)())
            await asyncio.sleep(0.1)
            assert not task.done()
            print(pid, flush=True)
            if await asyncio.to_thread(sys.stdin.buffer.readline, 32) == b"retire\n":
                os._exit(51)
            raise AssertionError("missing test handshake")

        async def denied(call):
            try:
                await call
            except Unsupported:
                return
            raise AssertionError("unavailable process operation succeeded")

        original = native_pool(reference)
        try:
            for fn, args, kwargs in (
                (plugin.calculate, ([3, 4],), {"scale": 3}),
                (plugin.later, ({"values": (1, False, None, b"a")},), {}),
            ):
                expected = await asyncio.to_thread(
                    original._process_worker, plugin.__name__ + "." + fn.__name__, *args, **kwargs,
                )
                wrapped = process(fn)
                assert wrapped.__wrapped__ is fn and wrapped.__name__ == fn.__name__
                assert await wrapped(*args, **kwargs) == expected
        finally:
            original.shutdown_pools()
        assert await plugin.decorated(10) == 11
        try:
            await process(plugin.failed)()
        except ValueError as error:
            assert type(error) is ValueError and str(error) == "invalid score"
        else:
            raise AssertionError("exception was swallowed")
        for fn in (plugin.network, plugin.environment, plugin.opaque, plugin.oversized, lambda: True, os.getpid):
            await denied(process(fn)())
        await denied(process(plugin.read_private)("never-opened"))
        await denied(process(plugin.later)(object()))
        recursive = []
        recursive.append(recursive)
        await denied(process(plugin.later)(recursive))
        for slow in (process(plugin.busy)(), process(plugin.later)("wait", 12)):
            task = asyncio.create_task(slow)
            await asyncio.sleep(0.1)
            queued = asyncio.create_task(identify())
            await asyncio.sleep(0)
            assert not task.done() and not queued.done()
            for pending in (queued, task):
                pending.cancel()
                try:
                    await pending
                except asyncio.CancelledError:
                    pass
                else:
                    raise AssertionError("process cancellation failed")
            assert await asyncio.wait_for(identify(), 2) == pid
        path.write_bytes(b"def identity(): return 0")
        await denied(identify())
        path.write_bytes(SOURCE.read_bytes())
        running = asyncio.create_task(process(plugin.later)("wait", 12))
        await asyncio.sleep(0.1)
        pool.shutdown_pools()
        pool.shutdown_pools()
        await denied(running)
        assert helper.process.poll() is not None
        try:
            await identify()
        except RuntimeError:
            pass
        else:
            raise AssertionError("retired function remained live")
    return {"sync": True, "async": True, "cancellation": True, "retirement": True, "isolated": True}


def abrupt_exit(command, cwd):
    import _winapi

    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=cwd,
                          creationflags=subprocess.CREATE_NO_WINDOW) as parent:
        child = int(parent.stdout.readline(64))
        handle = _winapi.OpenProcess(0x100000, False, child)
        try:
            assert _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT
            parent.stdin.write(b"retire\n")
            parent.stdin.flush()
            assert parent.wait(timeout=5) == 51
            assert _winapi.WaitForSingleObject(handle, 5000) == _winapi.WAIT_OBJECT_0
        finally:
            _winapi.CloseHandle(handle)
    return True


async def compare(pool):
    calling_loop = asyncio.get_running_loop()
    caller = threading.get_ident()
    context = ContextVar("test_pool_value", default="default")
    context.set("caller")

    # A sequential await is not a thread-affinity guarantee. Reserve nine
    # slots while comparing ContextVar retention on the tenth thread.
    reserve = threading.Barrier(10, timeout=5)
    free = threading.Event()

    @pool.to_thread
    def occupy():
        reserve.wait()
        if not free.wait(8):
            raise TimeoutError("fixture did not release reserved thread")

    occupied = [asyncio.create_task(occupy()) for _ in range(9)]
    await asyncio.to_thread(reserve.wait)

    def work(value, *, delta):
        previous = context.get()
        context.set("worker")
        return [value + delta, threading.get_ident() != caller, previous]

    decorated = pool.to_thread(work)
    first = await decorated(4, delta=3)
    second = await decorated(8, delta=2)

    @pool.run_in_thread_pool
    async def coro(number):
        await asyncio.sleep(0)
        return [
            number,
            threading.get_ident() != caller,
            asyncio.get_running_loop() is not calling_loop,
            context.get(),
        ]

    @pool.to_thread
    def returns_awaitable():
        async def later():
            return threading.get_ident() == caller

        return later()

    @pool.to_thread
    async def broken_async():
        raise ValueError("async failure")

    @pool.to_thread
    def broken():
        raise ValueError("sync failure")

    @pool.to_thread
    def cleared():
        try:
            return asyncio.get_event_loop() is None
        except RuntimeError:
            return True

    failures = []
    for func in (broken, broken_async):
        try:
            await func()
        except ValueError as exc:
            failures.append(str(exc))
    pending = await returns_awaitable()
    assert inspect.iscoroutine(pending)
    result = {
        "alias": pool.to_thread is pool.run_in_thread_pool,
        "metadata": decorated.__name__ == "work" and decorated.__wrapped__ is work,
        "sync": [first, second],
        "async": await coro(11),
        "loop_cleared": await cleared(),
        "caller_context_after": context.get(),
        "returned_awaitable_on_caller": await pending,
        "errors": failures,
    }
    free.set()
    await asyncio.gather(*occupied)
    assert result == {
        "alias": True,
        "metadata": True,
        "sync": [[7, True, "caller"], [10, True, "caller"]],
        "async": [11, True, True, "caller"],
        "loop_cleared": True,
        "caller_context_after": "caller",
        "returned_awaitable_on_caller": True,
        "errors": ["sync failure", "async failure"],
    }, result

    ready, release = threading.Event(), threading.Event()
    entered = set()
    lock = threading.Lock()

    @pool.to_thread
    def block(i):
        with lock:
            entered.add(threading.get_ident())
            if len(entered) == 10:
                ready.set()
        if not release.wait(8):
            raise TimeoutError("test gate never released")
        return i

    running = [asyncio.create_task(block(i)) for i in range(10)]
    try:
        assert await asyncio.to_thread(ready.wait, 5)
        queued = asyncio.create_task(block(11))
        await asyncio.sleep(0)
        pool.shutdown_pools()
        pool.shutdown_pools()
        try:
            await asyncio.wait_for(queued, 2)
        except asyncio.CancelledError:
            result["cancelled_queued"] = True
        try:
            await decorated(1, delta=0)
        except RuntimeError as exc:
            result["after_shutdown"] = type(exc).__name__
    finally:
        release.set()
    assert await asyncio.gather(*running) == list(range(10))
    result["finished_running"] = len(entered)
    assert result["cancelled_queued"] and result["after_shutdown"] == "RuntimeError"
    return result


async def check_authority(pool):
    from plugin_bindings import GsBind, _current, _transaction, binding_scope
    from port_errors import Unsupported
    from service_settings import ServiceSettings, _grant, management_scope

    settings = ServiceSettings(Path.cwd())
    owner = SimpleNamespace(name="probe")
    marker = threading.Event()
    release = threading.Event()

    def probe():
        denied = []
        try:
            settings.update("service", owner, {"enabled": True})
        except NotImplementedError:
            denied.append("management")
        try:
            with _transaction(GsBind, "actor", "astrbot", write=True):
                pass
        except NotImplementedError:
            denied.append("binding")
        return denied

    with (
        management_scope(writable=True),
        binding_scope("actor", "astrbot", True, writable=True),
    ):
        private = [ContextVar(name, default=None) for name in (
            "gsuid_db_write_session_probe", "command_reply", "gs_evidence_requester",
            "gs_call_tool_direct_invoke", "run_image_state",
        )]
        for variable in private:
            variable.set("caller")
        assert await pool.to_thread(probe)() == ["management", "binding"]
        assert _current.get() is not None and _grant.get().writable

        @pool.to_thread
        async def check_async():
            assert all(variable.get() is None for variable in private)
            return _current.get(), _grant.get(), probe()

        assert await check_async() == (None, None, ["management", "binding"])
        assert all(variable.get() == "caller" for variable in private)
        captured = copy_context()

        @pool.to_thread
        def late():
            marker.set()
            if not release.wait(5):
                raise TimeoutError("test gate never released")
            return captured.run(probe)

        running = asyncio.create_task(late())
        assert await asyncio.to_thread(marker.wait, 3)
    release.set()
    assert await running == ["management", "binding"]
    assert not settings.path.exists()
    try:
        await pool.to_process(lambda: True)()
    except Unsupported as exc:
        rejection = str(exc)
    else:
        raise AssertionError("process worker was allowed")
    return {
        "private_scope_in_thread": "denied",
        "revoked_copy_in_thread": "denied",
        "process": rejection,
    }


async def exercise(mode, worker, reference):
    fallback = getattr(getattr(socket, "_fallback_socketpair", None), "__code__", None)

    def isolated(event, args):
        # On Windows each ProactorEventLoop uses a self-connected loopback pair.
        if (
            event in ("socket.bind", "socket.connect")
            and sys._getframe(1).f_code is fallback
            and args[1][0] in ("127.0.0.1", "::1")
        ):
            return
        offline(event, args)

    sys.addaudithook(isolated)
    if mode == "native":
        pool = native_pool(reference)
    else:
        sys.path.insert(0, str(worker))
        from plugin_pool import install_pool
        from sayu_compat import package

        pool = install_pool(package)
    try:
        report = {"contract": await compare(pool)}
        if mode == "loader":
            fresh = install_pool(package)
            try:
                report["authority"] = await check_authority(fresh)
            finally:
                fresh.shutdown_pools()
            try:
                await pool.to_thread(str)(1)
            except RuntimeError:
                report["old_generation_closed"] = True
            assert report["old_generation_closed"]
        return report
    finally:
        pool.shutdown_pools()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument(
        "--reference", type=Path, default=REFERENCE
    )
    parser.add_argument("--child", choices=("loader", "native", "process", "abrupt"))
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.child in ("process", "abrupt"):
        report = asyncio.run(process_cases(args.worker, args.reference, args.child == "abrupt"))
    elif args.child:
        report = asyncio.run(exercise(args.child, args.worker, args.reference))
    else:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            worker = args.worker.resolve() if args.worker else work / "worker.pyz"
            if not args.worker:
                worker.write_bytes(worker_archive(
                    json.loads((ROOT / "profiles/lock.json").read_bytes())["waves"], offline=True,
                ))
            report = {
                "reference": REFERENCE_COMMIT,
                "sources": {"gsuid_core/pool.py": POOL_DIGEST},
                "worker_sha256": hashlib.sha256(worker.read_bytes()).hexdigest(),
            }
            for mode, exe in (
                ("native", sys.executable),
                ("loader", args.loader_python.resolve()),
                ("process", args.loader_python.resolve()),
            ):
                (work / mode).mkdir()
                output = work / mode / "observed.json"
                subprocess.run(
                    [
                        exe,
                        "-IB",
                        "-X",
                        "utf8",
                        __file__,
                        "--child",
                        mode,
                        "--worker",
                        str(worker),
                        "--reference",
                        str(args.reference.resolve()),
                        "--output",
                        str(output),
                    ],
                    cwd=work / mode,
                    check=True,
                    timeout=60,
                )
                report[mode] = json.loads(output.read_bytes())
            if os.name == "nt":
                (work / "abrupt").mkdir()
                report["process"]["parent_exit"] = abrupt_exit([
                    str(args.loader_python.resolve()), "-IB", str(Path(__file__).resolve()),
                    "--child", "abrupt", "--worker", str(worker), "--output", str(work / "unused.json"),
                ], work / "abrupt")
        assert report["native"]["contract"] == report["loader"]["contract"]
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
