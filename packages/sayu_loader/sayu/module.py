"""Bind one immutable worker and upstream source tree to a YGL module generation."""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import tempfile
import zipfile
from contextvars import Context
from pathlib import Path, PurePosixPath

from .. import _api_v2 as ygl
from .runtime import WORKERS
from .anonymous_http import AnonymousReads
from .anonymous_sources import PROFILE_MODULES, route_for_read
from .player_http import PlayerReads
from .player_sources import FORM_BINDINGS, FORM_CAPABILITY, PLAYER_BINDINGS


MAX_REPLY = 6 * 1024 * 1024
# Prepare dependencies only for an already slow IPC exchange in the final
# seconds of the host's budget. Neither value changes the actual deadline.
PREPARE_LEAD = 3.0
SLOW_EXCHANGE = 1.0
RECYCLE_CHECK_INTERVAL = 1.0


class OwnerDialogue:
    """Correlate worker prompts with one bound owner command, never a supplied target."""

    def __init__(self, scope):
        self.scope = scope
        self.nonce = os.urandom(16).hex()
        self.sequence = 0

    async def reply(self, frame):
        if (
            frame.keys() != {"ask", "invocation", "seq", "timeout"}
            or frame["invocation"] != self.nonce
            or type(frame["seq"]) is not int
            or frame["seq"] != self.sequence + 1
            or type(frame["timeout"]) not in (int, float)
            or not 0 <= frame["timeout"] <= 300
            or type(frame["ask"]) is not str
            or len(frame["ask"]) > 2048
            or re.search(r"ygl[scl]1_[0-9a-f]{64}", frame["ask"])
        ):
            raise ValueError("invalid owner prompt")
        self.sequence += 1
        ask = getattr(getattr(self.scope, "message", None), "ask", None)
        if not callable(ask):
            raise ygl.ServiceUnavailable()
        answer = await ask(frame["ask"], timeout=frame["timeout"])
        receipt = {"invocation": self.nonce, "seq": self.sequence}
        if answer is None:
            return {**receipt, "timeout": True}
        if (
            type(answer.text) is not str or not answer.text.strip()
            or len(answer.text) > 16384
            or re.search(r"ygl[scl]1_[0-9a-f]{64}", answer.text)
            or type(answer.event_ref) is not str or not answer.event_ref
        ):
            raise ygl.AccessDenied()
        message_id = hmac.new(
            self.nonce.encode(), answer.event_ref.encode(), "sha256"
        ).hexdigest()[:24]
        return {**receipt, "text": answer.text, "message_id": message_id}


class Factory:
    async def create(self, services):
        return Module(self.key, services)


class StarRailFactory(Factory):
    key = "starrail"


class GenshinFactory(Factory):
    key = "genshin"


class WavesFactory(Factory):
    key = "waves"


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


def profile_salt(data):
    """The running worker holds the profile lock before this call."""
    path = Path(data).with_name(Path(data).name + ".identity")
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            pending = Path(stream.name)
        try:
            pending.write_bytes(os.urandom(32))
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)
    salt = path.read_bytes()
    if len(salt) != 32:
        raise ValueError("invalid profile identity salt")
    return salt


async def cleanup_generation(folder):
    """Wait for private source removal without blocking unrelated host commands."""
    removal = asyncio.create_task(asyncio.to_thread(folder.cleanup))
    try:
        await asyncio.shield(removal)
    except asyncio.CancelledError:
        await removal
        raise


class Module:
    def __init__(self, key, services):
        self.key = key
        self.services = services
        self.generation = None
        self.tasks = set()
        self.revision = 0
        self.io = asyncio.Lock()
        self.process = None
        self.salt = os.urandom(32)
        self.lifecycle = asyncio.Lock()
        self.binding = None
        self.recovery = None
        self.retiring = None
        self.standby = None
        self.discarding = None
        self.active_exchange = None
        self.supervisor = None

    def handlers(self):
        # The original Waves query is owner-scoped. Public routes also expose
        # the SDK owner transport for copyable replies in a direct conversation.
        public = self.key != "waves"
        handlers = {
            "query": Command(self, "query", not public),
            "account": Command(self, "account", True),
        }
        for profile, operation in FORM_BINDINGS:
            if self.key == profile:
                handlers[operation] = Command(self, operation, True)
        if public:
            handlers["direct"] = Command(self, "direct", True)
        return ygl.ModuleHandlers(handlers, {}, {})

    def _arm_replacement(self, revision, process, deadline):
        loop = asyncio.get_running_loop()
        earliest = loop.time() + SLOW_EXCHANGE
        if deadline is None or deadline <= earliest:
            return None

        def prepare():
            if (
                self.revision != revision or self.generation is None
                or self.process is not process or self.standby is not None
                or (self.discarding is not None and not self.discarding.done())
            ):
                return
            # Only dependency imports run before activation. This task inherits
            # neither the caller's authority nor a copy of the chat request.
            activate = asyncio.Event()
            task = asyncio.create_task(self._boot(self.binding, activate))
            self.standby = (task, activate)

        return loop.call_at(max(earliest, deadline - PREPARE_LEAD), prepare, context=Context())

    def _discard_replacement(self):
        if self.standby is not None:
            task, _ = self.standby
            self.standby = None
            task.cancel()
            self.discarding = asyncio.gather(task, return_exceptions=True)

    async def _launch(self, binding):
        # Recovery gets here only after the old process has been reaped.
        if self.standby is not None:
            task, activate = self.standby
            self.standby = None
            activate.set()
            try:
                return await task
            except asyncio.CancelledError:
                # Stop can arrive between the child's successful return and
                # adoption by _restore. Nobody else owns that process yet.
                if task.done() and not task.cancelled() and task.exception() is None:
                    folder, process, _ = task.result()
                    try:
                        await close_worker(process, abort=True)
                    finally:
                        await cleanup_generation(folder)
                raise
        return await self._boot(binding)

    async def _boot(self, binding, activate=None):
        # Startup callbacks can themselves request a restart. Do not expose
        # such a process as ready, or let a damaged guard cause an endless loop.
        for _ in range(9):
            result = await self._boot_once(binding, activate)
            if result is not None:
                return result
            activate = None
        raise RuntimeError("worker startup restart limit exceeded")

    async def _boot_once(self, binding, activate):
        revision = self.revision
        folder = tempfile.TemporaryDirectory(prefix="sayu-generation-")
        root = Path(folder.name)
        staging = asyncio.create_task(asyncio.to_thread(stage, binding, root))
        process = None
        try:
            await asyncio.shield(staging)
            exe, *_, data = binding
            spawning = asyncio.create_task(spawn(exe, root, data, parked=activate is not None))
            try:
                process = await asyncio.shield(spawning)
            except asyncio.CancelledError:
                process = await spawning
                raise
            if activate is not None:
                async with asyncio.timeout(60):
                    if await read_frame(process) != {"prepared": True}:
                        raise RuntimeError("worker preparation failed")
                await activate.wait()
                if self.revision != revision or self.generation is None:
                    raise ygl.ServiceUnavailable()
                process.stdin.write(b'{"activate":true}\n')
                await process.stdin.drain()
            async with asyncio.timeout(60):
                hello = await read_frame(process)
            if process.recycle_marker.is_file():
                await close_worker(process)
                process = None
                await cleanup_generation(folder)
                return None
            if hello.get("ready") is not True:
                raise RuntimeError(
                    f"worker startup failed: {hello.get('error')} ({hello.get('type')})"
                )
            salt = await asyncio.to_thread(profile_salt, data)
            return folder, process, salt
        except BaseException:
            await asyncio.gather(staging, return_exceptions=True)
            try:
                if process is not None:
                    await close_worker(process, abort=True)
            finally:
                await cleanup_generation(folder)
            raise

    async def start(self):
        async with self.lifecycle:
            if self.generation is None:
                binding = tuple(WORKERS[self.key])
                self.generation, self.process, self.salt = await self._launch(binding)
                self.binding = binding
                self.supervisor = asyncio.create_task(self._supervise(self.revision), context=Context())

    async def _supervise(self, revision):
        # A job may request recycling while the worker waits for stdin. Never
        # inject control frames into account exchanges or interrupt a delivery.
        while self.generation is not None and revision == self.revision:
            await asyncio.sleep(RECYCLE_CHECK_INTERVAL)
            process = self.process
            if (process is None or (self.recovery is not None and not self.recovery.done())
                    or not await asyncio.to_thread(process.recycle_marker.is_file)):
                continue
            async with self.io:
                if (revision != self.revision or self.generation is None or self.process is not process):
                    continue
                self._retire_for_recycle(process)

    def _retire_for_recycle(self, process):
        self.process = None
        self.retiring = asyncio.create_task(close_worker(process), context=Context())
        self._begin_recovery()

    async def _restore(self, revision):
        if self.retiring is not None:
            retiring = self.retiring
            try:
                await asyncio.shield(retiring)
            finally:
                if retiring.done() and self.retiring is retiring:
                    self.retiring = None
        if revision != self.revision or self.generation is None:
            raise ygl.ServiceUnavailable()
        previous = self.generation
        self.generation, self.process, self.salt = await self._launch(self.binding)
        await cleanup_generation(previous)

    def _begin_recovery(self):
        if self.recovery is None or self.recovery.done():
            self.recovery = asyncio.create_task(self._restore(self.revision), context=Context())
            # Recovery may finish between commands with no waiter.
            self.recovery.add_done_callback(
                lambda task: None if task.cancelled() else task.exception()
            )
        return self.recovery

    async def stop(self):
        async with self.lifecycle:
            generation, self.generation = self.generation, None
            self.revision += 1
            self._discard_replacement()
            pending = set(self.tasks)
            if self.supervisor is not None:
                pending.add(self.supervisor)
                self.supervisor = None
            if self.active_exchange is not None:
                pending.add(self.active_exchange)
            if self.recovery is not None:
                pending.add(self.recovery)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if self.discarding is not None:
                await self.discarding
                self.discarding = None
            if self.retiring is not None:
                await self.retiring
            self.recovery = self.retiring = self.binding = None
            process, self.process = self.process, None
            try:
                if process is not None:
                    await close_worker(process)
            finally:
                if generation is not None:
                    await cleanup_generation(generation)

    async def check_health(self):
        ready = (
            self.generation is not None
            and self.process is not None
            and self.process.returncode is None
        )
        status = ygl.HealthStatus.AVAILABLE if ready else ygl.HealthStatus.UNAVAILABLE
        return ygl.HealthReport(
            {key: ygl.CapabilityHealth(status) for key in self.handlers().capabilities}
        )

    async def exchange(
        self, request, *, revision=None, owner_context=None, invocation_context=None
    ):
        if revision is None:
            revision = self.revision
        async with self.io:
            if self.generation is None or revision != self.revision:
                raise ygl.ServiceUnavailable()
            self.active_exchange = asyncio.current_task()
            reads = None
            try:
                if self.recovery is not None and not self.recovery.done() and self.process is not None:
                    await asyncio.shield(self.recovery)
                if (self.process is not None and self.process.returncode is None
                        and self.process.recycle_marker.is_file()):
                    self._retire_for_recycle(self.process)
                if self.process is None or self.process.returncode is not None:
                    try:
                        await asyncio.shield(self._begin_recovery())
                    except (RuntimeError, OSError, EOFError, ValueError) as exc:
                        raise ygl.ServiceUnavailable() from exc
                    if self.generation is None or revision != self.revision:
                        raise ygl.ServiceUnavailable()
                # This bit is minted only after binding the live SDK invocation.
                request = {
                    k: v for k, v in request.items()
                    if k not in ("owner_action", "anonymous_invocation", "player_invocation", "dialogue_invocation")
                }
                scope = None
                dialogue = None
                if owner_context is not None:
                    # Recheck Core's live owner proof after waiting for the worker.
                    scope = await self.services.scopes.bind(owner_context)
                    if (
                        scope.invocation is not owner_context
                        or getattr(owner_context, "origin", None) != "command"
                        or getattr(owner_context, "parent_id", None) is not None
                        or request.get("private_image") is not True
                        or request.get("capability_id")
                        != getattr(owner_context, "capability_id", None)
                        or request.get("event") != self.event(owner_context, True)
                    ):
                        raise ygl.AccessDenied()
                    request = {**request, "owner_action": True}
                    event = request["event"]
                    if (
                        event.get("bot_self_id") and event["message_id"]
                        and event["conversation_kind"] == "direct"
                        and owner_context.actor_id and owner_context.adapter_id
                        and owner_context.conversation_id
                        and getattr(owner_context, "grant_id", None) is None
                        and request["capability_id"] != FORM_CAPABILITY
                    ):
                        dialogue = OwnerDialogue(scope)
                        request["dialogue_invocation"] = dialogue.nonce
                player = None
                context = owner_context if owner_context is not None else invocation_context
                route = PLAYER_BINDINGS.get((self.key, request.get("capability_id")))
                if owner_context is not None and route is not None:
                    event = request["event"]
                    if (
                        context.module_id != f"sayu_loader/{route}"
                        or not context.actor_id
                        or not context.adapter_id
                        or not context.conversation_id
                        or event["conversation_kind"] != "direct"
                        or event["group_id"]
                    ):
                        raise ygl.AccessDenied()
                    nonce = os.urandom(16).hex()
                    player = PlayerReads(route, nonce, getattr(scope, "http", None))
                    request["player_invocation"] = nonce
                route = route_for_read(self.key, context)
                if route is not None:
                    if (
                        context.module_id != f"sayu_loader/{route}"
                        or context.capability_id != request.get("capability_id")
                    ):
                        raise ygl.AccessDenied()
                    if scope is None:
                        scope = await self.services.scopes.bind(context)
                    if scope.invocation is not context:
                        raise ygl.AccessDenied()
                    nonce = os.urandom(16).hex()
                    reads = AnonymousReads(route, nonce, scope.http, context)
                    request["anonymous_invocation"] = nonce
                encoded = (
                    json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n"
                )
                if len(encoded) > 16384:
                    raise ValueError("worker request too large")
                process = self.process
                if revision != self.revision or process is None:
                    raise ygl.ServiceUnavailable()
                deadline = (
                    getattr(context, "deadline", None)
                    if reads is not None or player is not None or dialogue is not None else None
                )
                if deadline is not None and deadline <= asyncio.get_running_loop().time():
                    raise TimeoutError
                alarm = None
                try:
                    async with asyncio.timeout_at(deadline):
                        process.stdin.write(encoded)
                        alarm = self._arm_replacement(revision, process, getattr(context, "deadline", None))
                        await process.stdin.drain()
                        while True:
                            reply = await read_frame(process)
                            if "ask" in reply:
                                if dialogue is None:
                                    raise ValueError("prompt outside owner invocation")
                                answer = await dialogue.reply(reply)
                            elif reply.keys() & {"player_get", "player_form", "role_session", "owner_form", "player_reference"}:
                                if player is None:
                                    raise ValueError("player read outside authorized account invocation")
                                answer = await player.reply(reply)
                            elif "get" in reply:
                                if reads is None:
                                    raise ValueError("worker read outside bound invocation")
                                answer = await reads.reply(reply)
                            else:
                                return reply
                            if revision != self.revision or process is not self.process:
                                raise ygl.ServiceUnavailable()
                            process.stdin.write(json.dumps(answer).encode("ascii") + b"\n")
                            await process.stdin.drain()
                except BaseException:
                    # Delivery is indeterminate from the first write. This request
                    # ends here. A fresh interpreter serves subsequent commands.
                    self.process = None
                    self.retiring = asyncio.create_task(
                        close_worker(process, abort=True)
                    )
                    if self.generation is not None and revision == self.revision:
                        self._begin_recovery()
                    await asyncio.shield(self.retiring)
                    raise
                finally:
                    if alarm is not None:
                        alarm.cancel()
                    if self.process is process:
                        self._discard_replacement()
            finally:
                if reads is not None:
                    reads.close()
                self.active_exchange = None

    def event(self, context, private=False):
        def opaque(field):
            value = getattr(context, field, None)
            if value is None:
                return ""
            return hmac.new(
                self.salt,
                json.dumps(
                    [getattr(context, "adapter_id", None), field, str(value)]
                ).encode(),
                "sha256",
            ).hexdigest()[:24]

        kind = getattr(context, "conversation_kind", None)
        if kind not in ("group", "direct"):
            kind = ""
        event = {
            "actor_id": opaque("actor_id"),
            "conversation_kind": kind,
            "adapter_id": getattr(context, "adapter_id", None) or "astrbot",
            "group_id": opaque("conversation_id") if kind == "group" else "",
            "message_id": opaque("invocation_id"),
        }
        if (
            getattr(context, "origin", None) == "command"
            and getattr(context, "parent_id", None) is None
        ):
            bot_self_id = getattr(context, "bot_self_id", None)
            if bot_self_id is not None:
                if not isinstance(bot_self_id, str):
                    raise ValueError("invalid command receiver identity")
                event["bot_self_id"] = bot_self_id
        return event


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


async def close_worker(process, *, abort=False):
    process.stdin.close()
    if not abort:
        try:
            async with asyncio.timeout(5):
                await process.wait()
                if process.returncode:
                    raise RuntimeError("worker shutdown failed")
                return
        except TimeoutError:
            pass
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    while await process.stdout.read(65536):
        pass
    await process.wait()
    if not abort:
        raise TimeoutError("worker did not finish its shutdown hooks")


class UnsupportedProjection(ValueError):
    pass


def text_blocks(parts, subject):
    # GenericDisplayRenderer turns embedded control characters into spaces.
    # One DTO line must produce exactly one output line, including blank rows.
    joined = "\n\n".join(parts).replace("\r\n", "\n").replace("\r", "\n")
    lines = joined.split("\n")
    if (
        len(lines) + 2 > 200
        or len("Sayu Loader\n" + subject + "\n" + joined) > 6000
        or any((ord(c) < 32 and c != "\n") or c in "\u2028\u2029" for c in joined)
    ):
        raise UnsupportedProjection("text exceeds the host display limits")
    blocks = []
    start = 0
    while start < len(lines):
        if len(blocks) >= 32:
            raise UnsupportedProjection("text exceeds the host block limit")
        if not lines[start].strip():
            if lines[start].strip(" "):
                raise UnsupportedProjection("unsupported spacing characters")
            blocks.append(ygl.TextBlock(lines[start], required=False))
            start += 1
            continue
        if len(lines) - start <= 32 - len(blocks) and all(
            line.strip() for line in lines[start:]
        ):
            blocks.extend(ygl.TextBlock(line) for line in lines[start:])
            break
        end = min(start + 51, len(lines))
        blocks.append(
            ygl.TableBlock(
                (lines[start],), tuple((line,) for line in lines[start + 1 : end])
            )
        )
        start = end
    return tuple(blocks)


ERRORS = {
    "player_read_unavailable": (ygl.ErrorCode.UNSUPPORTED, "此玩家查询缺少当前账号与用途对应的宿主授权。"),
    "player_exchange_unknown": (ygl.ErrorCode.UPSTREAM_ERROR, "发行方尚未确认这次凭据交换的结果。"),
    "no_match": (ygl.ErrorCode.NOT_FOUND, "未匹配到当前已加载的上游指令。"),
    "account_issuer_unavailable": (
        ygl.ErrorCode.UNSUPPORTED,
        "此账号操作需要受信宿主完成凭据验证，当前未接入。",
    ),
    "missing_port": (ygl.ErrorCode.UNSUPPORTED, "此上游功能需要尚未接入的接口或依赖。"),
    "unsupported_message": (
        ygl.ErrorCode.UNSUPPORTED,
        "此上游回复超出了当前投递能力。",
    ),
    "upstream_error": (ygl.ErrorCode.UPSTREAM_ERROR, "上游处理指令时发生错误。"),
    "timeout": (ygl.ErrorCode.UPSTREAM_ERROR, "上游处理指令超时。"),
}


class Command:
    def __init__(self, module, capability_id, private):
        self.module = module
        self.capability_id = capability_id
        self.private = private

    async def document(self, context, text, parts, privacy):
        if self.capability_id in ("account", FORM_CAPABILITY):
            # Raw account arguments can contain credentials. Asset descriptions
            # and fallbacks only need a stable label for the private response.
            text = "账户操作结果"
        if not isinstance(parts, list) or not 1 <= len(parts) <= 64:
            raise ValueError("invalid message chain")
        if any(isinstance(part, dict) and "poster" in part for part in parts):
            audience = ygl.Privacy.PRIVATE if self.private else ygl.Privacy.PUBLIC
            if (
                privacy is not audience
                or len(parts) != 1
                or parts[0].keys() != {"poster"}
            ):
                raise UnsupportedProjection(
                    "image pages require one supported audience and a single poster"
                )
            poster = parts[0]["poster"]
            if not isinstance(poster, dict) or poster.keys() != {
                "width",
                "height",
                "tiles",
            }:
                raise UnsupportedProjection("invalid image pages")
            width, height, tiles = poster["width"], poster["height"], poster["tiles"]
            if (
                type(width) is not int
                or type(height) is not int
                or not (
                    1 <= width <= 1536
                    and 1 <= height <= 8192
                    and width * height <= 8_000_000
                )
            ):
                raise UnsupportedProjection("invalid image dimensions")
            grid_width = max(400, width)
            columns = max(8, (grid_width + 95) // 96)
            cell_width = (grid_width + columns - 1) // columns
            cell_height = 128
            expected = columns * ((height + cell_height - 1) // cell_height)
            if not isinstance(tiles, list) or len(tiles) != expected or expected > 1000:
                raise UnsupportedProjection("incomplete image")
            items = []
            total = 0
            for i, encoded in enumerate(tiles):
                raw = base64.b64decode(encoded, validate=True)
                total += len(raw)
                if (
                    total > 4 * 1024 * 1024
                    or len(raw) > 1024 * 1024
                    or raw[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
                    or int.from_bytes(raw[16:20], "big") != cell_width
                    or int.from_bytes(raw[20:24], "big") != cell_height
                ):
                    raise UnsupportedProjection("invalid image tile")
                items.append(
                    ygl.cards.DenseCollageItem(
                        str(i + 1), 1, ygl.cards.Asset("png", raw)
                    )
                )
            pages = ygl.cards.DenseCollage(
                tuple(items),
                columns=columns,
                cell_width=cell_width,
                cell_height=cell_height,
                max_height=1024,
                max_pages=8,
                fit="contain",
            )
            card = ygl.cards.Document(
                text,
                (pages,),
                width=columns * cell_width,
                subtitle="同一张原图按从上到下的顺序阅读",
            )
            return ygl.DisplayDocument(
                "Sayu Loader",
                self.module.key,
                text_blocks(["原图未完整显示。"], self.module.key),
                card=card,
                privacy=privacy,
            )
        texts, blocks, images = [], [], []
        for part in parts:
            if isinstance(part, dict) and part.keys() == {"text"}:
                value = part["text"]
                if not isinstance(value, str) or not value.strip():
                    raise ValueError("invalid text")
                texts.append(value)
                blocks.append(ygl.cards.Text(value))
            elif isinstance(part, dict) and part.keys() == {"image"}:
                raw = base64.b64decode(part["image"], validate=True)
                if raw.startswith(b"\xff\xd8\xff"):
                    kind = "jpeg"
                elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
                    kind = "png"
                else:
                    raise UnsupportedProjection("unsupported image format")
                images.append(raw)
                blocks.append(
                    ygl.cards.Image(ygl.cards.Asset(kind, raw, text), height=640)
                )
            else:
                raise ValueError("invalid worker message part")
        card = None
        if images and privacy is ygl.Privacy.PRIVATE:
            if len(parts) != 1 or not images[0].startswith(b"\x89PNG\r\n\x1a\n"):
                raise UnsupportedProjection("owner transport requires a single PNG")
            scope = await self.module.services.scopes.bind(context)
            ref = await scope.resources.store(
                "image/png",
                images[0],
                visibility=ygl.CacheVisibility.USER,
                ttl_seconds=300,
            )
            fallback = (ygl.ImageBlock(ref.asset_id, text, privacy, text, True),)
        elif images:
            if len(images) != 1:
                raise UnsupportedProjection("public projection requires one image")
            fallback = text_blocks([*texts, "图片未显示。"], self.module.key)
            card = ygl.cards.Document(text, tuple(blocks))
        else:
            fallback = text_blocks(texts, self.module.key)
        return ygl.DisplayDocument(
            "Sayu Loader", self.module.key, fallback, card=card, privacy=privacy
        )

    async def invoke(self, context, parameters):
        module = self.module
        # Core can retain the handler while its module is disabled and enabled.
        # Each invocation belongs to the generation active when it enters.
        revision = module.revision
        if module.generation is None:
            raise ygl.ServiceUnavailable()
        privacy = ygl.Privacy.PRIVATE if self.private else ygl.Privacy.PUBLIC
        task = asyncio.current_task()
        module.tasks.add(task)
        error = "upstream_error"
        try:
            text = parameters["text"]
            request = {
                "text": text,
                "capability_id": self.capability_id,
                "event": module.event(context, self.private),
                "private_image": privacy is ygl.Privacy.PRIVATE,
            }
            # Core owns the dispatch deadline, including time spent in the worker queue.
            owner_command = (
                self.private
                and getattr(context, "origin", None) == "command"
                and context.parent_id is None
                and context.capability_id == self.capability_id
                and context.actor_id
                and context.adapter_id
                and context.conversation_id
            )
            if self.capability_id in ("account", FORM_CAPABILITY) and (
                not owner_command
                or request["event"]["conversation_kind"] != "direct"
            ):
                raise ygl.AccessDenied()
            reply = await module.exchange(
                request,
                revision=revision,
                owner_context=context if owner_command else None,
                invocation_context=context if module.key in PROFILE_MODULES else None,
            )
            if "handled_no_output" in reply:
                status = getattr(ygl.ResultStatus, "HANDLED_NO_OUTPUT", None)
                if (
                    status is None
                    or reply.keys() != {"handled_no_output"}
                    or reply["handled_no_output"] is not True
                    or context.origin != "command"
                    or context.parent_id is not None
                ):
                    raise UnsupportedProjection()
                return ygl.CapabilityResult("sayu-command", status, privacy=privacy)
            if "error" not in reply:
                document = await self.document(
                    context, text, reply["parts"], privacy
                )
                return ygl.CapabilityResult(
                    "sayu-command",
                    ygl.ResultStatus.SUCCESS,
                    document,
                    privacy=privacy,
                )
            error = reply["error"]
        except UnsupportedProjection:
            error = "unsupported_message"
        except (ygl.AccessDenied, ygl.InvalidInvocation):
            raise
        except TimeoutError:
            error = "timeout"
        except (OSError, EOFError, ValueError, TypeError, KeyError):
            pass
        finally:
            module.tasks.discard(task)
        code, message = ERRORS.get(error, ERRORS["upstream_error"])
        return ygl.CapabilityResult(
            "sayu-error",
            ygl.ResultStatus.ERROR,
            error=ygl.ErrorDetail(code, message),
            privacy=privacy,
        )
