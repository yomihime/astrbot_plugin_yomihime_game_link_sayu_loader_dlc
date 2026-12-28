"""Real worker subprocesses record requests before replying on the framed pipe."""

import asyncio
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]
from contracts.support.runtime_fixture import sample_plugins  # noqa: E402


MODULE = ROOT / "packages/sayu_loader/sayu/module.py"
WORKER = """
import json,os,sys,time
from pathlib import Path
data=Path(sys.argv[2]);data.mkdir(exist_ok=True)
def record(label):
    with (data/'journal').open('a',encoding='utf8') as stream:
        stream.write(json.dumps([label,os.getpid()])+'\\n')
def send(obj):
    b=json.dumps(obj).encode()
    sys.stdout.buffer.write(len(b).to_bytes(4,'big')+b)
    sys.stdout.buffer.flush()
def gate(name):
    while (data/name).exists():
        time.sleep(.01)
if os.environ.pop('SAYU_WAIT_FOR_ACTIVATION', None) == '1':
    send({'prepared':True})
    if sys.stdin.buffer.readline(64) != b'{"activate":true}\\n':sys.exit(2)
    record('activated')
record('boot')
gate('delay-start')
send({'ready':True})
for line in sys.stdin:
    request=json.loads(line)
    label=request['text']
    record(label)
    if label.startswith('prompt-'):
        nonce=request.get('dialogue_invocation','')
        send(dict(ask="choose",timeout=2,seq=1,invocation=nonce))
        response=json.loads(sys.stdin.readline())
        send(dict(answer=response.get("text"),pid=os.getpid()))
        continue
    if label.startswith('anonymous-'):
        nonce=request.get('anonymous_invocation','')
        for i in (1,2) if label in ('anonymous-twice','anonymous-repeat') else (1,):
            seq=1 if label=='anonymous-repeat' else i
            send({'get':'sayu_kuro_ip','invocation':nonce,'seq':seq,'timeout_ms':4000})
            response=json.loads(sys.stdin.readline())
            if response['seq']!=seq:raise ValueError('mismatched reply')
        send({'parts':[{'text':'done'}]})
        continue
    if label=='broker':
        import atexit,resource_broker
        broker=resource_broker.activate(Path(sys.argv[0]).resolve())
        broker.__enter__()
        atexit.register(broker.__exit__,None,None,None)
        while not Path('broker.pid').is_file():
            time.sleep(.01)
        (data/'broker-tree').write_text(json.dumps([os.getpid(),resource_broker.CLIENT.process.pid,int(Path('broker.pid').read_text())]))
    if label=='exit':os._exit(1)
    if label=='bad':
        sys.stdout.buffer.write(b'\\x00'*4);sys.stdout.buffer.flush()
        continue
    gate('delay-reply')
    send({'label':label,'parts':[{'text':label}],'pid':os.getpid(),'owner':request.get('owner_action',False),'prefix':sys.prefix})
if (data/'delay-stop').exists():
    record('stopping')
    gate('delay-stop')
"""


def adapter(binding):
    # Import the production adapter with only the SDK symbols resolved at import.
    package = ModuleType("recovery_fixture")
    sdk = package._api_v2 = ModuleType("recovery_fixture._api_v2")
    sdk.ServiceUnavailable = type("Unavailable", (RuntimeError,), {})
    sdk.AccessDenied = type("AccessDenied", (RuntimeError,), {})
    sdk.InvalidInvocation = type("InvalidInvocation", (RuntimeError,), {})
    sdk.HttpRequest = lambda source, path, **fields: SimpleNamespace(
        source_id=source, path=path, **fields
    )
    sdk.SourceHttpError = type("SourceHttpError", (RuntimeError,), {})
    sdk.Privacy = SimpleNamespace(PRIVATE="private", PUBLIC="public")
    sdk.ErrorCode = SimpleNamespace(NOT_FOUND=1, UNSUPPORTED=2, UPSTREAM_ERROR=3)
    sdk.ModuleHandlers = lambda capabilities, *_: SimpleNamespace(
        capabilities=capabilities
    )
    runtime = ModuleType("recovery_fixture.sayu.runtime")
    runtime.WORKERS = {"probe": binding}
    runtime.PLUGINS = sample_plugins()
    runtime.PLUGINS["probe"] = ("ProbeFactory", {"query": "public", "account": "owner"})
    spec = importlib.util.spec_from_file_location(
        "recovery_fixture.sayu.module", MODULE
    )
    subpackage = ModuleType("recovery_fixture.sayu")
    subpackage.__path__ = [str(MODULE.parent)]
    target = importlib.util.module_from_spec(spec)
    with patch.dict(
        sys.modules,
        {
            package.__name__: package,
            subpackage.__name__: subpackage,
            runtime.__name__: runtime,
        },
    ):
        spec.loader.exec_module(target)
    return target


class WorkerRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.data = root / "private"
        worker, source = root / "worker.pyz", root / "src.zip"
        with ZipFile(worker, "w") as output:
            output.writestr("__main__.py", WORKER)
            for name in ("resource_broker.py", "port_errors.py"):
                output.write(MODULE.parents[3] / "worker" / name, name)
            output.writestr(
                "game_profile.py",
                "import os\nfrom pathlib import Path\nPUBLIC_RESOURCES_ONLY=True\nPath('broker.tmp').write_text(str(os.getpid()))\nPath('broker.tmp').replace('broker.pid')\n",
            )
        with ZipFile(source, "w") as output:
            output.writestr("probe/__init__.py", "")
        self.adapter = adapter(
            (
                sys.executable,
                str(worker),
                hashlib.sha256(worker.read_bytes()).hexdigest(),
                str(source),
                hashlib.sha256(source.read_bytes()).hexdigest(),
                str(self.data),
            )
        )
        self.module = self.adapter.Module("probe", None)
        await self.module.start()
        self.addAsyncCleanup(self.module.stop)

    def records(self, label):
        rows = (self.data / "journal").read_text("utf8").splitlines()
        return [pid for item, pid in map(json.loads, rows) if item == label]

    async def wait_for(self, label, count=1):
        async with asyncio.timeout(5):
            while len(self.records(label)) < count:
                await asyncio.sleep(0.01)

    def request(self, label):
        return self.module.exchange({"text": label})

    async def test_repeated_start_cancellation_does_not_orphan_the_new_child(self):
        await self.module.stop()
        spawned, release = asyncio.Event(), asyncio.Event()
        children = []
        spawn = self.adapter.spawn

        async def hold_result(exe, root, data, **options):
            child = await spawn(exe, root, data, **options)
            children.append((child, root))
            spawned.set()
            await release.wait()
            return child

        with patch.object(self.adapter, "spawn", hold_result):
            initial = asyncio.create_task(self.module.start())
            try:
                await asyncio.wait_for(spawned.wait(), 5)
                for _ in range(2):
                    initial.cancel()
                    await asyncio.sleep(0)
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(initial, 5)
                (child, root), = children
                self.assertIsNotNone(child.returncode)
                self.assertFalse(root.exists())
                self.assertIsNone(self.module.process)
            finally:
                release.set()
                await asyncio.gather(initial, return_exceptions=True)
                for child, _ in children:
                    if child.returncode is None:
                        await self.adapter.close_worker(child, abort=True)
        await self.module.start()
        self.assertNotEqual((await self.request("reopened"))["pid"], child.pid)

    async def test_stop_cancelled_during_shutdown_and_again_while_reaping(self):
        original = self.module.process
        folder = Path(self.module.generation.name)
        gate = self.data / "delay-stop"
        gate.touch()
        draining, release = asyncio.Event(), asyncio.Event()
        read = original.stdout.read

        async def held_drain(size):
            draining.set()
            await release.wait()
            return await read(size)

        with patch.object(original.stdout, "read", held_drain):
            stopping = asyncio.create_task(self.module.stop())
            try:
                await self.wait_for("stopping")
                stopping.cancel()
                await asyncio.wait_for(draining.wait(), 2)
                stopping.cancel()
                await asyncio.sleep(0)
                self.assertFalse(stopping.done())
                self.assertTrue(folder.exists())
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(stopping, 3)
                self.assertIsNotNone(original.returncode)
                self.assertFalse(folder.exists())
            finally:
                release.set()
                gate.unlink()
                await asyncio.gather(stopping, return_exceptions=True)
                if original.returncode is None:
                    await self.adapter.close_worker(original, abort=True)
        await self.module.stop()
        await self.module.start()
        self.assertNotEqual((await self.request("reopened"))["pid"], original.pid)

    async def test_cancel_during_task_drain_cannot_skip_worker_cleanup(self):
        original = self.module.process
        folder = Path(self.module.generation.name)
        waiting, release = asyncio.Event(), asyncio.Event()

        async def handler():
            try:
                await asyncio.Future()
            finally:
                waiting.set()
                await release.wait()

        task = asyncio.create_task(handler())
        self.module.tasks.add(task)
        await asyncio.sleep(0)
        stopping = asyncio.create_task(self.module.stop())
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            stopping.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(stopping, 3)
            self.assertIsNotNone(original.returncode)
            self.assertFalse(folder.exists())
        finally:
            release.set()
            self.module.tasks.discard(task)
            await asyncio.gather(stopping, task, return_exceptions=True)

    async def test_cancel_stop_while_worker_is_retiring(self):
        original = self.module.process
        folder = Path(self.module.generation.name)
        gate = self.data / "delay-stop"
        gate.touch()
        self.module._retire_for_recycle(original)
        try:
            await self.wait_for("stopping")
            stopping = asyncio.create_task(self.module.stop())
            await asyncio.sleep(0)
            stopping.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(stopping, 3)
            self.assertIsNotNone(original.returncode)
            self.assertFalse(folder.exists())
            self.assertIsNone(self.module.retiring)
        finally:
            gate.unlink()
            if original.returncode is None:
                await self.adapter.close_worker(original, abort=True)
        await self.module.stop()
        await self.module.start()
        self.assertEqual((await self.request("new"))["pid"], self.module.process.pid)

    async def test_recycle_waits_for_active_exchange_and_retires_exactly_once(self):
        process = self.module.process
        gate = self.data / "delay-reply"
        gate.touch()
        pending = asyncio.create_task(self.request("in-flight"))
        await self.wait_for("in-flight")
        process.recycle_marker.touch()
        await asyncio.sleep(self.adapter.RECYCLE_CHECK_INTERVAL + 0.1)
        self.assertIs(self.module.process, process)
        self.assertFalse(pending.done())
        gate.unlink()
        self.assertEqual((await pending)["pid"], process.pid)
        fresh = await self.request("after")
        self.assertNotEqual(fresh["pid"], process.pid)
        self.assertEqual(process.returncode, 0)
        self.assertEqual(self.records("boot"), [process.pid, fresh["pid"]])
        self.assertEqual(self.records("in-flight"), [process.pid])
        self.assertFalse(process.recycle_marker.exists())

    async def test_pending_recycle_cannot_revive_disabled_module(self):
        process, supervisor = self.module.process, self.module.supervisor
        async with self.module.io:
            process.recycle_marker.touch()
            await asyncio.sleep(self.adapter.RECYCLE_CHECK_INTERVAL + 0.1)
            await self.module.stop()
        self.assertTrue(supervisor.done())
        self.assertIsNone(self.module.process)
        self.assertEqual(process.returncode, 0)
        self.assertEqual(self.records("boot"), [process.pid])
        await self.module.start()
        self.assertNotEqual(process.pid, self.module.process.pid)
        self.assertEqual(self.records("boot"), [process.pid, self.module.process.pid])

    async def test_anonymous_frames_and_cancellation(self):
        from unittest.mock import AsyncMock

        self.module.key = "waves"
        source = AsyncMock(
            return_value=SimpleNamespace(
                status_code=200,
                body=b"192.0.2.1",
                final_url="https://event.kurobbs.com/event/ip",
            )
        )
        context = SimpleNamespace(
            module_id="sayu_loader/sayuww", capability_id="account", deadline=None
        )
        scope = SimpleNamespace(invocation=context, http=SimpleNamespace(fetch=source))
        self.module.services = SimpleNamespace(
            scopes=SimpleNamespace(bind=AsyncMock(return_value=scope))
        )

        async def invoke(label):
            return await self.module.exchange(
                {"text": label, "capability_id": "account"}, invocation_context=context
            )

        for foreign in ("sayuww", "other/sayuww", "sayu_loader/sayugs"):
            with self.subTest(module_id=foreign), patch.object(context, "module_id", foreign):
                with self.assertRaises(self.adapter.ygl.AccessDenied):
                    await invoke("anonymous-foreign")
        self.assertFalse(self.records("anonymous-foreign"))
        self.module.services.scopes.bind.assert_not_awaited()
        self.assertEqual((await invoke("anonymous-twice"))["parts"], [{"text": "done"}])
        self.assertEqual(source.await_count, 2)
        with self.assertRaises(ValueError):
            await invoke("anonymous-repeat")
        self.assertEqual(source.await_count, 3)
        self.assertEqual(len(self.records("anonymous-repeat")), 1)
        await self.request("ready")
        # An ordinary unbound exchange cannot mint a read from supplied input.
        with self.assertRaises(ValueError):
            await self.module.exchange(
                {"text": "anonymous-unguarded", "anonymous_invocation": "f" * 32}
            )
        self.assertEqual(source.await_count, 3)
        await self.request("ready")
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def slow(_):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        source.side_effect = slow
        pending = asyncio.create_task(invoke("anonymous-cancel"))
        await asyncio.wait_for(started.wait(), 2)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertTrue(cancelled.is_set())
        await self.request("ready")
        self.assertEqual(len(self.records("anonymous-cancel")), 1)
        self.assertEqual(source.await_count, 4)
        context.deadline = asyncio.get_running_loop().time() + 0.1
        with self.assertRaises(TimeoutError):
            await invoke("anonymous-deadline")
        self.assertEqual(source.await_count, 5)
        await self.request("ready")
        with self.assertRaises(TimeoutError):
            await invoke("anonymous-expired")
        self.assertFalse(self.records("anonymous-expired"))
        self.assertEqual(source.await_count, 5)

    async def test_command_uses_callers_deadline(self):
        from unittest.mock import AsyncMock

        sdk = self.adapter.ygl
        sdk.ResultStatus = SimpleNamespace(SUCCESS="success")
        sdk.CapabilityResult = lambda kind, status, doc, **kwargs: (status, doc)
        command = self.module.handlers().capabilities["query"]
        process = self.module.process
        gate = self.data / "delay-reply"
        gate.touch()
        loop = asyncio.get_running_loop()
        clock = loop.time
        with patch.object(command, "document", AsyncMock(return_value="delivered")):
            async with asyncio.timeout(60):
                pending = asyncio.create_task(command.invoke(None, {"text": "long"}))
                await self.wait_for("long")
                # Advance beyond the old 20-second module timer, keeping the
                # actual enclosing deadline and IPC exchange alive.
                with patch.object(loop, "time", lambda: clock() + 25):
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)
                    gate.unlink()
                    self.assertEqual(await pending, ("success", "delivered"))
        self.assertEqual(self.records("long"), [process.pid])
        self.assertIs(self.module.process, process)

    @unittest.skipUnless(
        os.name == "nt", "Windows worker and venv launcher process handles"
    )
    async def test_force_retirement_reaps_real_broker_tree_and_keeps_venv(self):
        import _winapi
        from contextlib import ExitStack

        first = self.module.process
        hello = await self.request("identity")
        self.assertEqual(hello["pid"], first.pid)
        self.assertEqual(Path(hello["prefix"]), Path(sys.prefix))
        gate = self.data / "delay-reply"
        gate.touch()
        task = asyncio.create_task(self.request("broker"))
        tree = self.data / "broker-tree"
        async with asyncio.timeout(5):
            while not tree.is_file():
                await asyncio.sleep(0.01)
        pids = json.loads(tree.read_text())
        self.assertEqual(pids[0], first.pid)
        self.assertNotEqual(pids[0], pids[-1])
        with ExitStack() as handles:
            watched = []
            for pid in set(pids):
                handle = _winapi.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
                handles.callback(_winapi.CloseHandle, handle)
                self.assertEqual(
                    _winapi.WaitForSingleObject(handle, 0), _winapi.WAIT_TIMEOUT
                )
                watched.append(handle)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            for handle in watched:
                self.assertEqual(
                    await asyncio.to_thread(_winapi.WaitForSingleObject, handle, 5000),
                    _winapi.WAIT_OBJECT_0,
                )
        gate.unlink()
        new = await self.request("next")
        self.assertNotEqual(new["pid"], first.pid)
        self.assertEqual(new["pid"], self.module.process.pid)

    async def test_private_account_handler_needs_observed_conversation_kind(self):
        for profile in ("genshin", "starrail", "waves"):
            module = self.adapter.Module(profile, None)
            handlers = module.handlers().capabilities
            self.assertTrue(handlers["account"].private)
            self.assertEqual(handlers["account"].capability_id, "account")
            self.assertEqual(handlers["query"].private, profile == "waves")
            for kind, expected in [
                (None, ""),
                ("unknown", ""),
                ("direct", "direct"),
                ("group", "group"),
            ]:
                event = module.event(
                    SimpleNamespace(conversation_kind=kind, conversation_id="room"),
                    True,
                )
                self.assertEqual(event["conversation_kind"], expected)
                self.assertEqual(bool(event["group_id"]), kind == "group")

    async def test_only_root_commands_project_the_receiving_bot(self):
        module = self.adapter.Module("waves", None)
        ctx = SimpleNamespace(origin="command", actor_id="sender", adapter_id="test:adapter")
        original = module.event(ctx)
        self.assertNotIn("bot_self_id", original)
        for receiver in ("first", "second"):
            ctx.bot_self_id = receiver
            self.assertEqual(module.event(ctx), {**original, "bot_self_id": receiver})
        ctx.parent_id = "previous"
        self.assertEqual(module.event(ctx), original)
        ctx.parent_id = None
        ctx.origin = "llm_tool"
        self.assertEqual(module.event(ctx), original)
        ctx.origin = "command"
        ctx.bot_self_id = None
        self.assertEqual(module.event(ctx), original)
        ctx.bot_self_id = object()
        with self.assertRaises(ValueError):
            module.event(ctx)

    async def test_stop_during_recovery_hello_reaps_replacement(self):
        (self.data / "delay-start").touch()
        with self.assertRaises(EOFError):
            await self.request("exit")
        await self.wait_for("boot", 2)
        pending = asyncio.create_task(self.request("pending"))
        await asyncio.sleep(0)
        await asyncio.wait_for(self.module.stop(), 5)
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertIsNone(self.module.process)
        self.assertEqual(len(self.records("boot")), 2)
        self.assertEqual(self.records("pending"), [])
        with self.assertRaises(self.adapter.ygl.ServiceUnavailable):
            await self.request("stale")

    async def test_account_rejects_forged_or_unbound_invocation(self):
        sdk = self.adapter.ygl
        handler = self.module.handlers().capabilities["account"]
        ctx = SimpleNamespace(
            origin="command",
            parent_id=None,
            capability_id="account",
            actor_id="actor",
            adapter_id="adapter",
            conversation_id="dm",
            conversation_kind="direct",
        )

        async def bind(view):
            return SimpleNamespace(invocation=ctx)

        self.module.services = SimpleNamespace(scopes=SimpleNamespace(bind=bind))
        for kind in (None, "group"):
            ctx.conversation_kind = kind
            with self.assertRaises(sdk.AccessDenied):
                await handler.invoke(ctx, {"text": "denied"})
        ctx.conversation_kind = "direct"
        req = {
            "text": "probe",
            "private_image": True,
            "capability_id": "account",
            "event": self.module.event(ctx, True),
        }
        with self.assertRaises(sdk.AccessDenied):
            await self.module.exchange({**req, "event": {}}, owner_context=ctx)
        with self.assertRaises(sdk.AccessDenied):
            await self.module.exchange(
                {**req, "capability_id": "direct"}, owner_context=ctx
            )
        self.assertFalse(
            (await self.module.exchange({**req, "owner_action": True}))["owner"]
        )
        self.assertTrue((await self.module.exchange(req, owner_context=ctx))["owner"])
        self.assertEqual(self.records("denied"), [])

    async def test_cancelled_question_never_replays_or_reuses_the_pending_pipe(self):
        entered = asyncio.Event()

        async def ask(prompt, *, timeout):
            self.assertEqual((prompt, timeout), ("choose", 2))
            entered.set()
            await asyncio.Event().wait()

        view = SimpleNamespace(
            origin="command", parent_id=None, capability_id="direct",
            adapter_id="adapter", actor_id="actor", conversation_kind="direct",
            conversation_id="dm", bot_self_id="receiver", invocation_id="first",
        )

        async def bind(context):
            self.assertIs(context, view)
            return SimpleNamespace(invocation=view, message=SimpleNamespace(ask=ask))

        self.module.services = SimpleNamespace(scopes=SimpleNamespace(bind=bind))
        request = {
            "text": "prompt-pending", "event": self.module.event(view, True),
            "capability_id": "direct", "private_image": True,
        }
        original = self.module.process
        pending = asyncio.create_task(self.module.exchange(request, owner_context=view))
        await asyncio.wait_for(entered.wait(), 5)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertIsNotNone(original.returncode)
        self.assertNotEqual((await self.request("fresh"))["pid"], original.pid)
        self.assertEqual(len(self.records("prompt-pending")), 1)

    async def test_unbound_questions_and_ambiguous_prompt_frames_fail_closed(self):
        with self.assertRaises(ValueError):
            await self.module.exchange({"text": "prompt-forged", "dialogue_invocation": "f" * 32})
        self.assertEqual(len(self.records("prompt-forged")), 1)
        port = self.adapter.OwnerDialogue(SimpleNamespace())
        valid = {"ask": "question", "timeout": 1, "seq": 1, "invocation": port.nonce}
        for change in (
            {"target": "other"}, {"seq": True}, {"seq": 2}, {"invocation": "wrong"},
            {"timeout": float("nan")}, {"ask": "ygls1_" + "a" * 64},
        ):
            with self.assertRaises(ValueError):
                await port.reply({**valid, **change})
        with self.assertRaises(self.adapter.ygl.ServiceUnavailable):
            await port.reply(valid)
        with self.assertRaises(ValueError):
            await port.reply(valid)

    async def test_owner_image_descriptor_omits_raw_account_arguments(self):
        sdk = self.adapter.ygl
        sdk.CacheVisibility = SimpleNamespace(USER="user")
        sdk.cards = SimpleNamespace(
            Asset=lambda *args: args, Image=lambda *args, **kw: args
        )
        sdk.ImageBlock = lambda *args: args
        sdk.DisplayDocument = lambda *args, **kw: (args, kw)
        ctx = object()
        stored = []

        async def store(mime, raw, *, visibility, ttl_seconds):
            stored.append((mime, visibility))
            return SimpleNamespace(asset_id="private-image")

        async def bind(view):
            return SimpleNamespace(
                invocation=view, resources=SimpleNamespace(store=store)
            )

        self.module.services = SimpleNamespace(scopes=SimpleNamespace(bind=bind))
        # The output adapter validates the PNG signature. Use a complete 1x1 PNG.
        data = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9WlWW9sAAAAASUVORK5CYII="
        self.assertTrue(base64.b64decode(data).startswith(b"\x89PNG"))
        doc = (
            await self.module.handlers()
            .capabilities["account"]
            .document(
                ctx, "private-input-marker", [{"image": data}], sdk.Privacy.PRIVATE
            )
        )
        self.assertNotIn("private-input-marker", repr(doc))
        self.assertIn("账户操作结果", repr(doc))
        self.assertEqual(stored, [("image/png", "user")])

    async def test_queue_and_owner_proof_cancellation_leave_process_intact(self):
        original = self.module.process
        gate = self.data / "delay-reply"
        gate.touch()
        active = asyncio.create_task(self.request("active"))
        await self.wait_for("active")
        queued = asyncio.create_task(self.request("queued"))
        await asyncio.sleep(0)
        queued.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await queued
        gate.unlink()
        self.assertEqual((await active)["pid"], original.pid)
        binding = asyncio.Event()

        async def bind(_):
            binding.set()
            await asyncio.Future()

        self.module.services = SimpleNamespace(scopes=SimpleNamespace(bind=bind))
        waiting = asyncio.create_task(
            self.module.exchange({"text": "owner"}, owner_context=object())
        )
        await binding.wait()
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        self.assertEqual((await self.request("next"))["pid"], original.pid)
        self.assertEqual(self.records("queued") + self.records("owner"), [])
        self.assertEqual(self.records("boot"), [original.pid])

    async def parked(self):
        original = self.module.process
        gate = self.data / "delay-reply"
        gate.touch()
        prepared = asyncio.Event()
        workers = []
        read = self.adapter.read_frame

        async def observe(process):
            reply = await read(process)
            if reply.get("prepared"):
                workers.append(process)
                prepared.set()
            return reply

        context = SimpleNamespace(deadline=asyncio.get_running_loop().time() + 3)
        with patch.object(self.adapter, "read_frame", observe), patch.object(
            self.adapter, "SLOW_EXCHANGE", 0.01
        ):
            pending = asyncio.create_task(
                self.module.exchange({"text": "inflight"}, invocation_context=context)
            )
            await asyncio.wait_for(prepared.wait(), 5)
        self.assertEqual(self.records("boot"), [original.pid])
        self.assertFalse(self.records("activated"))
        self.assertEqual(self.records("inflight"), [original.pid])
        self.assertIs(self.module.process, original)
        (replacement,) = workers
        return pending, original, replacement, gate

    async def test_slow_success_discards_unactivated_interpreter(self):
        pending, original, spare, gate = await self.parked()
        gate.unlink()
        self.assertEqual((await pending)["pid"], original.pid)
        await asyncio.wait_for(spare.wait(), 5)
        self.assertFalse(self.records("activated"))
        self.assertEqual((await self.request("after"))["pid"], original.pid)
        self.assertEqual(self.records("boot"), [original.pid])

    async def test_stop_reaps_parked_interpreter_without_activation(self):
        pending, original, spare, gate = await self.parked()
        await asyncio.wait_for(self.module.stop(), 5)
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertIsNotNone(original.returncode)
        self.assertIsNotNone(spare.returncode)
        self.assertFalse(self.records("activated"))
        self.assertIsNone(self.module.standby)
        gate.unlink()
        await self.module.start()
        self.assertNotEqual((await self.request("new"))["pid"], spare.pid)

    async def test_activation_waits_for_retirement_and_never_replays(self):
        pending, original, spare, gate = await self.parked()
        retiring = asyncio.Event()
        release = asyncio.Event()
        close = self.adapter.close_worker

        async def delayed(process, **kwargs):
            if process is original:
                retiring.set()
                await release.wait()
            await close(process, **kwargs)

        with patch.object(self.adapter, "close_worker", delayed):
            pending.cancel()
            try:
                await asyncio.wait_for(retiring.wait(), 5)
                self.assertIsNone(spare.returncode)
                self.assertFalse(self.records("activated"))
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        gate.unlink()
        self.assertEqual((await self.request("new"))["pid"], spare.pid)
        self.assertIsNotNone(original.returncode)
        self.assertEqual(self.records("activated"), [spare.pid])
        self.assertEqual(self.records("inflight"), [original.pid])
        self.assertEqual(self.records("boot"), [original.pid, spare.pid])

    async def test_indeterminate_delivery_recovers_without_replay(self):
        for label, exc in (("exit", EOFError), ("bad", ValueError)):
            original = self.module.process
            with self.assertRaises(exc):
                await asyncio.wait_for(self.request(label), 5)
            next_reply = await asyncio.wait_for(self.request("next-" + label), 5)
            self.assertNotEqual(next_reply["pid"], original.pid)
            self.assertEqual(self.records(label), [original.pid])
            self.assertIsNotNone(original.returncode)

    async def test_stop_waits_for_old_source_removal_without_blocking_the_loop(self):
        old = self.module.generation
        old_path = Path(old.name)
        remove = old.cleanup
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        threads = []

        def held_removal():
            threads.append(threading.get_ident())
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise TimeoutError("host could not run while removing old sources")
            remove()

        with patch.object(old, "cleanup", held_removal):
            try:
                with self.assertRaises(ValueError):
                    await self.request("bad")
                await asyncio.wait_for(entered.wait(), 5)
                self.assertEqual(len(threads), 1)
                self.assertNotEqual(threads[0], threading.get_ident())
                self.assertTrue(old_path.is_dir())
                recovery = self.module.recovery
                stopping = asyncio.create_task(self.module.stop())
                await asyncio.sleep(0)
                self.assertFalse(stopping.done())
                self.assertFalse(recovery.done())
            finally:
                release.set()
            await asyncio.wait_for(stopping, 5)
        self.assertFalse(old_path.exists())
        self.assertIsNone(self.module.process)
        self.assertEqual(len(self.records("bad")), 1)

    async def test_failed_start_finishes_private_source_cleanup_off_loop(self):
        await self.module.stop()
        binding = list(self.adapter.WORKERS["probe"])
        binding[4] = "0" * 64
        remove = TemporaryDirectory.cleanup
        observed = []

        def record_removal(folder):
            observed.append((threading.get_ident(), Path(folder.name)))
            remove(folder)

        with patch.dict(self.adapter.WORKERS, {"probe": tuple(binding)}):
            with patch.object(TemporaryDirectory, "cleanup", record_removal):
                with self.assertRaisesRegex(ValueError, "source archive digest changed"):
                    await self.module.start()
        self.assertEqual(len(observed), 1)
        thread, folder = observed[0]
        self.assertNotEqual(thread, threading.get_ident())
        self.assertFalse(folder.exists())
        self.assertEqual(len(self.records("boot")), 1)

    async def test_cancel_after_write_and_cancel_while_restoring(self):
        first = self.module.process
        reply = self.data / "delay-reply"
        reply.touch()
        startup = self.data / "delay-start"
        startup.touch()
        active = asyncio.create_task(self.request("written"))
        await self.wait_for("written")
        active.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await active
        await self.wait_for("boot", 2)
        unsent = asyncio.create_task(self.request("unsent"))
        await asyncio.sleep(0)
        unsent.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await unsent
        reply.unlink()
        startup.unlink()
        result = await asyncio.wait_for(self.request("survivor"), 5)
        self.assertEqual(self.records("boot"), [first.pid, result["pid"]])
        self.assertEqual(self.records("written"), [first.pid])
        self.assertEqual(self.records("unsent"), [])

    async def test_cached_handler_accepts_new_invocation_after_reenable(self):
        from unittest.mock import AsyncMock

        sdk = self.adapter.ygl
        sdk.ResultStatus = SimpleNamespace(SUCCESS="success")
        sdk.CapabilityResult = lambda kind, status, doc, **kwargs: (status, doc)
        command = self.module.handlers().capabilities["query"]
        context = SimpleNamespace(origin="command", actor_id="actor", adapter_id="local")
        first = self.module.process
        with patch.object(command, "document", AsyncMock(return_value="delivered")):
            self.assertEqual(
                await command.invoke(context, {"text": "first"}), ("success", "delivered")
            )
            await self.module.stop()
            with self.assertRaises(sdk.ServiceUnavailable):
                await command.invoke(context, {"text": "while-disabled"})
            await self.module.start()
            second = self.module.process
            self.assertEqual(
                await command.invoke(context, {"text": "second"}), ("success", "delivered")
            )
        self.assertIsNotNone(first.returncode)
        self.assertEqual(self.records("first"), [first.pid])
        self.assertEqual(self.records("second"), [second.pid])
        self.assertEqual(self.records("while-disabled"), [])

    async def test_retired_generation_and_queued_exchange_cannot_restart(self):
        command = self.module.handlers().capabilities["query"]
        revision = self.module.revision
        original = self.module.process
        gate = self.data / "delay-reply"
        gate.touch()
        active = asyncio.create_task(self.request("written"))
        await self.wait_for("written")
        queued = asyncio.create_task(self.request("queued"))
        queued_command = asyncio.create_task(command.invoke(None, {"text": "queued-command"}))
        await asyncio.sleep(0)
        self.assertIn(queued_command, self.module.tasks)
        await self.module.stop()
        with self.assertRaises(asyncio.CancelledError):
            await active
        with self.assertRaises(self.adapter.ygl.ServiceUnavailable):
            await queued
        with self.assertRaises(asyncio.CancelledError):
            await queued_command
        with self.assertRaises(self.adapter.ygl.ServiceUnavailable):
            await self.request("after")
        self.assertEqual(len(self.records("boot")), 1)
        gate.unlink()
        await self.module.start()
        with self.assertRaises(self.adapter.ygl.ServiceUnavailable):
            await self.module.exchange({"text": "stale"}, revision=revision)
        self.assertEqual(self.records("written"), [original.pid])
        self.assertFalse(self.records("queued-command"))
        self.assertEqual(
            self.records("queued") + self.records("after") + self.records("stale"), []
        )
