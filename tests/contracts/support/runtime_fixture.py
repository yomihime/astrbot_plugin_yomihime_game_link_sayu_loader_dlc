"""Test message phases, identity, host registry and private worker bindings."""

import ast
import asyncio
from contextlib import asynccontextmanager, contextmanager, nullcontext
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
MODULE = ROOT / "packages/sayu_loader/sayu/module.py"


PHASES = [
    [
        "cpinspect payload",
        "cporder",
        "cpstate",
        "cpfail",
        "cpnomatch",
        "cpstate",
        "cpadmin",
        "cpgroup",
        "cpgroup",
        "cpdirect",
        "cpdirect",
        "cpadmin",
    ],
    ["cpstate", "state"],
]


def private_env(home, *, inherit=(), tmpdir=False):
    """Redirect child state to its scratch directory, inheriting only named inputs."""
    allowed = {"SYSTEMROOT", "WINDIR", "LANG", *inherit}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    paths = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "XDG_CACHE_HOME")
    env.update(dict.fromkeys(paths, str(home)))
    if tmpdir:
        env["TMPDIR"] = str(home)
    return env


def profile_libraries(executable):
    prefix = Path(executable).parent.parent
    if os.name == "nt":
        return prefix / "Lib/site-packages"
    return next((prefix / "lib").glob("python*/site-packages"))


def event_for(phase, number):
    direct = phase == 0 and number in (9, 10)
    actor = "actor"
    if phase == 0 and 8 <= number <= 11:
        actor = "actor2"
    if phase == 0 and number == 12:
        actor = "owner"
    return {
        "actor_id": actor,
        "group_id": "" if direct else "room",
        "adapter_id": "astrbot",
        "conversation_kind": "direct" if direct else "group",
        "message_id": f"m{number}",
    }


class RevocableAccess:
    """Use the same live permission for synchronous and async SDK checks."""

    def __init__(self, sdk):
        self.sdk = sdk
        self.active = True

    def check(self):
        if not self.active:
            raise self.sdk.AccessDenied()

    async def check_async(self):
        self.check()


@contextmanager
def offline_broker(archive, *, unexpected=PermissionError):
    """Run the archived resource process with the socket guard installed before the first request."""
    archive = str(archive)

    class Broker(subprocess.Popen):
        def __init__(self, argv, **kwargs):
            if argv[:3] != [sys.executable, "-IB", "-c"] or argv[4:] != [archive]:
                raise unexpected("unexpected resource child")
            prelude = (
                "import sys;sys.path.insert(0,sys.argv[1]);"
                "from worker_storage import install_offline_guard;install_offline_guard();"
            )
            super().__init__([*argv[:3], prelude + argv[3], archive], **kwargs)

    with patch.object(subprocess, "Popen", Broker):
        yield


@contextmanager
def reply_pipe(host, *, once=False, failure_frame=None):
    """Send the bridge's actual replies back through the worker's blocking stdin."""
    pending = []
    read, write = os.pipe()
    with (
        os.fdopen(read, "rb") as incoming,
        os.fdopen(write, "wb", buffering=0) as outgoing,
        patch.object(sys, "stdin", SimpleNamespace(buffer=incoming)),
    ):
        async def respond(frame):
            try:
                reply = await host.reply(frame)
                outgoing.write(json.dumps(reply).encode("ascii") + b"\n")
            except BaseException:
                # Always release the blocking reader, even on a failed host assertion.
                if failure_frame is not None:
                    outgoing.write(failure_frame)
                else:
                    outgoing.close()
                raise
            if once:
                outgoing.close()

        def send(frame):
            if once:
                assert not pending
            pending.append(asyncio.create_task(respond(frame)))

        yield send, pending


@asynccontextmanager
async def player_channel(module, service, actor, adapter, *, once=False):
    from player_http import player_scope
    from sayu_loader.sayu.player_http import PlayerReads

    nonce = os.urandom(16).hex()
    host = PlayerReads(module, nonce, service)
    with reply_pipe(host, once=once) as (send, pending), player_scope(module, nonce, send, actor, adapter):
        try:
            yield pending
        finally:
            await asyncio.gather(*pending)


def command_scope(sdk, view, *, http=None):
    """Supply the same message identity to private and public command probes."""
    async def command_input():
        return sdk.CommandInput(message_ref=view.invocation_id)

    return SimpleNamespace(
        invocation=view,
        message=SimpleNamespace(command_input=command_input),
        http=SimpleNamespace() if http is None else http,
    )


def worker_bindings(archive):
    """Read only the unique WORKERS declaration, independent of manifest field order."""
    module = ast.parse(archive.read("packages/sayu_loader/sayu/runtime.py"))
    declarations = [
        stmt.value
        for stmt in module.body
        if isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
        and stmt.targets[0].id == "WORKERS"
    ]
    if len(declarations) != 1:
        raise ValueError("expected exactly one WORKERS declaration")
    bindings = ast.literal_eval(declarations[0])
    if not isinstance(bindings, dict):
        raise ValueError("WORKERS must be a dictionary")
    return bindings


def sample_plugins():
    with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
        from sayu_build.plugin_profiles import registry, sample_locks

    manifest = json.loads(
        (ROOT / "packages/sayu_loader/yomihime.manifest.json").read_bytes()
    )
    return registry(sample_locks(), manifest)


def install_sample_runtime(sdk):
    """Expose a fresh, unbound sample registry before the child imports the adapter."""
    sys.modules["sayu_loader._api_v2"] = sdk
    runtime = ModuleType("sayu_loader.sayu.runtime")
    runtime.PLUGINS = sample_plugins()
    runtime.WORKERS = {}
    sys.modules[runtime.__name__] = runtime
    return runtime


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


def select_side(side, worker):
    """A contract process must import its subject from exactly one side."""
    from contracts.support.native_contract import offline

    sys.addaudithook(offline)
    root = Path.cwd()
    sys.path.insert(0, str(root if side == "native" else worker))
    return root


@asynccontextmanager
async def installed_runtime(source, package, data, prefix="", **options):
    """Provide a registered runtime without starting plugin hooks or granting access."""
    from plugin_runtime import PluginRuntime
    from sayu_compat import install

    install(package, prefix, data, **options)
    runtime = PluginRuntime(data)
    try:
        runtime.install(source, package)
        yield runtime
    finally:
        await runtime.stop()


@asynccontextmanager
async def started_plugin(source, package, data, prefix="", **options):
    """Run plugin startup with a write grant that expires before the test."""
    from plugin_runtime import PluginRuntime
    from sayu_compat import install
    from service_settings import management_scope

    install(package, prefix, data, source_root=source, **options)
    runtime = PluginRuntime(data)
    try:
        with management_scope(writable=True):
            await runtime.start(source, package)
        yield runtime
    finally:
        await runtime.stop()


def rpc_runtime(side, worker):
    """Select a native peer or the worker with the default private fixture installed."""
    root = select_side(side, worker)
    if side == "native":
        return nullcontext()
    return installed_runtime(root, "fixture", root / "data")
