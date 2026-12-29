"""Mount verified bundles and exercise the host's actual command and admin ports."""

from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import runpy
import secrets
import shutil
import sys
import time
from types import SimpleNamespace
from zipfile import ZipFile


def sha(data):
    return sha256(data).hexdigest()


def core_test_root(args, root):
    checkout = args.core.resolve()
    archive = getattr(args, "core_archive", None)
    expected = getattr(args, "core_archive_sha256", None)
    if archive is None and expected is None:
        return checkout
    if not archive or not expected or not getattr(args, "core_commit", None):
        raise ValueError("packaged Core requires its archive, SHA-256 and reference commit")
    # Hash and extract the same open file, using the paired Core's own manifest verifier.
    with archive.open("rb") as stream:
        if sha256(stream.read()).hexdigest() != expected:
            raise ValueError("Core archive SHA-256 mismatch")
        stream.seek(0)
        scripts = checkout / "scripts"
        sys.path.insert(0, str(scripts))
        try:
            verifier = runpy.run_path(str(scripts / "repository_archive.py"))
            verifier["repository_files"](stream)
        finally:
            sys.path.remove(str(scripts))
        stream.seek(0)
        package = root / "core"
        package.mkdir()
        with ZipFile(stream) as frozen:
            if json.loads(frozen.read("BUILD.json"))["source_commit"] != args.core_commit:
                raise ValueError("Core archive commit differs from the fixture checkout")
            frozen.extractall(package)
    # The release omits the controlled issuer and adapter fixtures.
    shutil.copytree(
        checkout / "tests", package / "tests", ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
    )
    # The adapter event fixture imports these build helpers for its own test module.
    for name in ("build_release.py", "build_dashboard_zip.py", "release_envelope.py"):
        target = package / "scripts" / name
        if not target.exists():
            shutil.copyfile(scripts / name, target)
    # The current build helper reads Vite's path map at import time. It is a
    # test-only build input, never an overlay on a packaged Core resource.
    asset_map = Path("pages/frontend/src/asset-paths.json")
    if (checkout / asset_map).is_file() and not (package / asset_map).exists():
        (package / asset_map).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(checkout / asset_map, package / asset_map)
    return package


def command_port(ingress, accepting, *, scenario=None):
    """Use Core's event-scoped port for both command inputs and ordered replies."""
    import yomihime_game_link_sdk as sdk

    if not hasattr(sdk, "CommandReply") and not getattr(scenario, "command_images", False):
        from tests.services.test_admin_operations import _MessagePort

        return None, getattr(scenario, "message_port", _MessagePort()), None

    from tests.host.test_astrbot_runtime import _Context, _MessageChain
    from ygl_test_subject.adapters.astrbot.message_port import AstrBotMessagePort
    from ygl_test_subject.presentation.command_card import CommandCardRenderer
    from ygl_test_subject.yomihime_game_link_sdk.contexts import InvocationOrigin

    context = _Context()
    port = AstrBotMessagePort(
        context, image_factory=bytes, plain_factory=str, chain_factory=_MessageChain,
        command_current=lambda value: accepting() and ingress.validate(InvocationOrigin.COMMAND, value),
    )
    if scenario is not None:
        scenario.deliveries = context.calls
    return context, port, CommandCardRenderer()


def check_command_frames(
    outcome, deliveries, conversation, *,
    adapter="test-platform-1", message_kind="FriendMessage", privacy="private",
):
    """Require the adapter event to contain the original frames in order."""
    result = outcome.result
    assert result.privacy.value == privacy and result.document is None
    assert outcome.output.status.value == "sent" and outcome.output.receipt is not None
    assert result.command_reply is not None
    frames = result.command_reply.frames
    assert frames and len(deliveries) == len(frames)
    for frame, (target, message) in zip(frames, deliveries, strict=True):
        assert target == f"{adapter}:{message_kind}:{conversation}"
        for part in frame:
            assert part.kind in ("image", "text")
            assert isinstance(part.data, bytes if part.kind == "image" else str)
        assert list(message.chain) == [p.data for p in frame]
    return [part for _, message in deliveries for part in message.chain]


def private_frame(result, kind):
    """Require exactly one private frame with one part of the expected kind."""
    assert result.status.value == "success" and result.privacy.value == "private"
    assert result.document is None
    ((part,),) = result.command_reply.frames
    assert part.kind == kind
    return part.data


def private_text(result):
    if hasattr(result, "command_reply"):
        text = private_frame(result, "text")
        assert isinstance(text, str)
        return text
    assert result.status.value == "success" and result.privacy.value == "private"
    assert result.document.privacy.value == "private"
    (part,) = result.document.ordered_blocks
    return part.text


def private_frame_image(result):
    image = private_frame(result, "image")
    assert type(image) is bytes and image
    return image


def check_private_image(result):
    if hasattr(result, "command_reply"):
        private_frame_image(result)
    else:
        assert result.status.value == "success"
        assert [b.kind for b in result.document.ordered_blocks] == ["image"]


def document_lines(document, *, require_text=False):
    lines = []
    for block in getattr(document, "ordered_blocks", ()):
        if block.kind == "text":
            lines.append(block.text)
        elif block.kind == "table":
            lines.extend([*block.columns, *(str(c) for row in block.rows for c in row)])
        elif require_text:
            raise ValueError("unexpected non-text response block")
    return lines


def result_text(result, *, separator="\n"):
    """Keep original text intact for command replies and read historical SDK tables separately."""
    if hasattr(result, "command_reply"):
        return private_text(result)
    return separator.join(document_lines(result.document, require_text=True))


@contextmanager
def isolated_loader_imports():
    """Retain Core across phases, unloading only the DLC extracted by this phase."""
    previous = set(sys.modules)
    paths = sys.path[:]
    try:
        yield
    finally:
        sys.path[:] = paths
        for name in sys.modules.keys() - previous:
            if name.partition(".")[0] in {"sayu_loader", "sayu_player_fixture_state"}:
                sys.modules.pop(name, None)


def mount_release(args, destination, sdk):
    """Verify and import the exact bytes under test, including every published member."""
    from ygl_test_subject.extensions.hot_update_protocol import (
        b05_manifest_bytes,
        parse_package_manifest,
        parse_release,
    )

    frozen = args.package.read_bytes()
    assert sha256(frozen).hexdigest() == args.sha256
    with ZipFile(BytesIO(frozen)) as archive:
        members = parse_release(archive.read("release.json"))["files"]
        for member in members:
            assert sha256(archive.read(member["path"])).hexdigest() == member["sha256"]
        raw = archive.read("packages/sayu_loader/yomihime.manifest.json")
        manifest = json.loads(b05_manifest_bytes(parse_package_manifest(raw, host_install=True)))
        archive.extractall(destination)

    sys.path.insert(0, str(destination / "packages"))
    sys.modules["sayu_loader._api_v2"] = sdk
    from sayu_loader.sayu import module as loader

    assert Path(loader.__file__).resolve().is_relative_to(destination / "packages")
    return loader, manifest, len(members)


def owner_database(profile, identity):
    owner, adapter = identity["actor_id"], identity["adapter_id"]
    key = sha(json.dumps([adapter, owner], ensure_ascii=True).encode())
    return profile / "orm" / (key + ".sqlite3"), owner, adapter


def relocate_profile(loader, key, profile):
    binding = loader.WORKERS[key]
    for filename, digest in (binding[1:3], binding[3:5]):
        assert sha256(Path(filename).read_bytes()).hexdigest() == digest
    assert profile.resolve() != Path(binding[-1]).resolve()
    loader.WORKERS[key] = (*binding[:-1], str(profile))
    return binding


def single_route(args, root, sdk, key, factory, *, profile=None):
    """Mount one sealed module in a fresh test extension."""
    from ygl_test_subject.extensions.disk_manifest import parse_manifest

    loader, manifest, count = mount_release(args, root / "package", sdk)
    binding = relocate_profile(loader, key, profile or root / "profile")
    route = {"genshin": "sayugs", "starrail": "sayusr", "waves": "sayuww"}[key]
    (spec,) = (m for m in manifest["modules"] if m["route"] == route)
    manifest["modules"] = [spec]
    manifest["module_order"] = [spec["module_id"]]
    spec["factory_entry"] = factory + ":Factory"
    raw = json.dumps(manifest).encode()
    parse_manifest(raw)
    extension = root / "extensions/sayu_loader"
    extension.mkdir(parents=True)
    (extension / "yomihime.manifest.json").write_bytes(raw)
    return binding, route, extension, count


def delivery_core(stack, root, ingress, owner, *, renderer, message_port, **services):
    """A single extension with private storage and a loopback-only delivery peer."""
    import yomihime_game_link_sdk as sdk
    from ygl_test_subject.infrastructure.http_transport import AioHttpTransport
    from ygl_test_subject.infrastructure.secret_codec import AESGCMSecretCodec
    from ygl_test_subject.services.core_runtime import CoreRuntime

    transport = AioHttpTransport()
    stack.push_async_callback(transport.close)
    key = secrets.token_bytes(32)
    return CoreRuntime(
        database=root / "db.sqlite",
        extension_root=root / "extensions",
        file_root=root / "files",
        secret_root=root / "secrets",
        secret_codec=AESGCMSecretCodec(SimpleNamespace(get_key=lambda: key)),
        http_transport=transport,
        renderer=renderer,
        message_port=message_port,
        display_limits=sdk.DisplayLimits(2, 4096),
        admin_context_validator=lambda *_: False,
        host_ingress_validator=ingress.validate,
        host_message_current_validator=ingress.current,
        config_principal_id="fixture",
        identity_namespace="fixture",
        pump_interval=3600,
        cleanup_timeout=10,
        managed_module_owners={owner},
        **services,
    )


def module_switch(core, source, *, subject="fixture"):
    """Issue and retire a distinct, revision-bound grant for each state transition."""
    from ygl_test_subject.core.contracts.administration import AdminOperation

    admin = core.admin_authorization.register_source(
        source,
        resources=core.admin_operations.module_resources(),
        operations={AdminOperation.SET_ENABLED},
    )

    async def change(owner, enabled):
        request = object()
        grant = admin.issue(
            subject=subject,
            request=request,
            expiry=time.time() + 60,
            operations=admin.operations,
            resources=admin.resources,
            live=lambda actual: actual is request,
        )
        try:
            return await core.admin_operations.set_enabled(
                None, owner, enabled,
                expected_registry_revision=core.registry.snapshot().revision,
                authorization=grant,
            )
        finally:
            admin.end(grant)

    return change
