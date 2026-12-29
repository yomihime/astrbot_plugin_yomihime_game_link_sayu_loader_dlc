"""Per-generation ownership for plugin-supplied SDK channels and media spools."""

import asyncio
from contextvars import Context, ContextVar
from functools import lru_cache, wraps
import inspect
from hashlib import sha256
from pathlib import Path
import tempfile
from weakref import WeakKeyDictionary, ref

from port_errors import Unsupported


def _guard_method(method):
    """Bind the public SDK method, including handles saved before a delivery ends."""
    if inspect.iscoroutinefunction(method):
        @wraps(method)
        async def guarded(self, *args, **kwargs):
            self._require()
            result = await method(self._delegate, *args, **kwargs)
            self._require()
            return result
    else:
        @wraps(method)
        def guarded(self, *args, **kwargs):
            self._require()
            return method(self._delegate, *args, **kwargs)
    return guarded


@lru_cache(maxsize=2)
def _bound_type(api):
    # Keep the SDK's interfaces and method signatures, including static
    # protocol checks. Private SDK calls execute on the actual backend.
    class Bound(api):
        def __init__(self, delegate, require):
            self._delegate = delegate
            self._require = require
            if hasattr(api, "rm"):
                self._resources = _bound_type(type(delegate.rm))(delegate.rm, require)

    for name, member in vars(api).items():
        if name.startswith("_"):
            continue
        if inspect.isfunction(member):
            setattr(Bound, name, _guard_method(member))
        elif isinstance(member, property):
            getter = member.fget
            if name == "rm":
                def resources(self):
                    self._require()
                    return self._resources

                setattr(Bound, name, property(resources))
            else:
                setattr(Bound, name, property(_guard_method(getter)))
    return Bound


class WorkerPorts:
    """An SDK channel can carry frames. It cannot grant access to a YGL command."""

    def __init__(self, runtime, check):
        self._layout = runtime.layout
        self._partition = runtime.orm.history.partition
        self.check = check
        self.retired = False
        self._pending = set()
        self._operations = set()
        self._root = None
        self._clients = WeakKeyDictionary()
        self._callers = WeakKeyDictionary()
        self._io = ContextVar("ipc_io")

    def spawn(self, loop, coro):
        """Track delayed pushes and waiter releases, including scheduled callbacks."""
        if self.retired:
            coro.close()
            raise Unsupported("IPC worker has stopped")
        # Only log batches, catalog updates and waiter cancellations are
        # scheduled here. Do not lend the sender's context to the channel.
        task = loop.create_task(coro, context=Context())
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        return task

    async def resume(self, awaitable):
        result = await awaitable
        self.check()
        return result

    def owner(self, name):
        self.check()
        if name and name != self._layout.owner:
            raise Unsupported("RPC outside this plugin")
        return self._layout.owner

    def partition(self):
        self.check()
        try:
            return self._io.get()
        except LookupError:
            return self._partition(allow_unbound=True)

    async def run_io(self, operation, *args, **kwargs):
        # Resolve the task-bound partition before leaving the event loop. Only
        # the SDK codec or filesystem operation may use this borrowed key.
        key = self.partition()

        def invoke():
            token = self._io.set(key)
            try:
                self.check()
                return operation(*args, **kwargs)
            finally:
                self._io.reset(token)

        operation_task = asyncio.create_task(asyncio.to_thread(invoke))
        self._operations.add(operation_task)
        operation_task.add_done_callback(self._operations.discard)
        try:
            result = await asyncio.shield(operation_task)
        except asyncio.CancelledError:
            # A thread can still touch the spool after its caller is cancelled.
            await asyncio.gather(operation_task, return_exceptions=True)
            raise
        if self.partition() != key:
            raise Unsupported("IPC delivery changed during I/O")
        return result

    def spool(self, path=None):
        key = self.partition()
        if self._root is None:
            from gsuid_core.data_store import get_res_path

            parent = get_res_path(["IMAGE_TEMP", "ipc_spool"])
            self._root = tempfile.TemporaryDirectory(dir=parent, prefix="channel-")
        directory = Path(self._root.name) / sha256(repr(key).encode()).hexdigest()
        if path is not None and Path(path).absolute() != directory:
            raise Unsupported("unexpected SDK spool directory")
        if directory.resolve() != directory:
            raise Unsupported("redirected SDK spool directory")
        directory.mkdir(exist_ok=True)
        return directory

    def validate_url(self, url):
        import game_profile
        import resource_broker

        self.check()
        if resource_broker.CLIENT is None or not getattr(game_profile, "PUBLIC_RESOURCES_ONLY", False):
            raise Unsupported("remote RM media requires a resource grant")
        resource_broker.allowed(url, game_profile)

    async def fetch(self, url):
        self.validate_url(url)
        from gsuid_core.utils.image.utils import sget

        return (await sget(url)).content

    def check_path(self, plugin, raw):
        from gsuid_core.data_store import gs_data_path

        plugin = self.owner(plugin)
        path = Path(raw.removeprefix("file://")).absolute()
        roots = (self._layout.root, gs_data_path / plugin, gs_data_path / "plugins" / plugin)
        if (path.drive.startswith("\\\\") or not any(path.is_relative_to(root) for root in roots)
                or ".." in path.parts or path.resolve() != path
                or (path.is_file() and path.stat().st_nlink != 1)):
            raise PermissionError("RM local path outside plugin scope")

    def check_blob(self, directory, name, ref=None):
        from gscore_sdk.runtime.spool import sanitize_plugin_slug

        root = self.spool(directory)
        folder = root / sanitize_plugin_slug(self.owner(name))
        if folder.resolve() != folder:
            raise Unsupported("redirected SDK media directory")
        if ref is not None:
            path = Path(ref.spool_path)
            if (path.parent != folder or path.suffix != ".bin" or path.resolve() != path
                    or (path.is_file() and path.stat().st_nlink != 1)):
                raise Unsupported("invalid SDK media reference")
        return root

    def prepare_batch(self, store, owners, staged, limit):
        # RM.__contains__ hides other deliveries. Do not let a collision with
        # one of those keys commit a prefix of this batch or transfer a handle.
        for resource_id, _ in staged:
            store.check_write(resource_id)
        new_ids = {rid for rid, _ in staged if rid not in owners}
        if len(new_ids) + len(owners) > limit:
            for rid in set(owners).difference(store.owners):
                owners.pop(rid)
            if len({rid for rid, _ in staged}.union(owners)) > limit:
                raise PermissionError("RM ownership table saturated")

    def backend(self, client, implementation, channel, **settings):
        ports = self

        def require():
            ports.require(client)

        class Requests:
            @property
            def closed(self):
                return ports.retired or channel.closed

            async def request(self, frame, **kwargs):
                require()
                response = await channel.request(frame, **kwargs)
                require()
                return response

            async def push(self, frame, **kwargs):
                # The SDK shields waiter release even after cancellation.
                from gscore_sdk.wire.rpc_frames import SessionWaitCancel

                if isinstance(frame, SessionWaitCancel):
                    ports.check()
                else:
                    require()
                return await channel.push(frame, **kwargs)

        return _bound_type(implementation)(implementation(Requests(), **settings), require)

    def bind(self, client, plugin, directory):
        path = self.check_blob(directory, plugin)
        self._clients[client] = self.partition()
        return path

    def bind_client(self, client):
        # SQL transactions cannot survive into another invocation, even for
        # the same user. Do not retain the task through its binding owner.
        from plugin_bindings import _current

        self._clients[client] = self.partition()
        owner = _current.get()
        self._callers[client] = ref(owner) if owner is not None else None

    def require_client(self, client):
        from plugin_bindings import _current

        self.require(client)
        owner = self._callers[client]
        if owner is not None and owner() is not _current.get():
            raise Unsupported("RPC client belongs to another invocation")

    def require(self, client):
        if client not in self._clients or self._clients[client] != self.partition():
            raise Unsupported("SDK channel belongs to another delivery")

    async def retire(self):
        # Only the tasks scheduled by the proxy belong to this generation.
        # The caller owns its channel and is responsible for closing it.
        self.retired = True
        pending = self._pending.copy()
        pending.discard(asyncio.current_task())
        for task in pending:
            task.cancel()
        try:
            if pending or self._operations:
                await asyncio.gather(*pending, *self._operations, return_exceptions=True)
        finally:
            self._clients.clear()
            self._callers.clear()
            if self._root is not None:
                self._root.cleanup()
                self._root = None
