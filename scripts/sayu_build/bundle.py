"""Read only the declared DLC sources, even outside a Git checkout."""

from hashlib import sha256
from pathlib import Path
import tomllib

from sayu_build import ROOT
from sayu_build.snapshot import safe_name

MYS_API_PATH = "plugin_mys_schema/api.py"
MYS_API_SHA256 = "b6f646873c79ba4987b8e9fba4ef6ae4be7310e194a67c1beb7e6e6ec99a85cc"
MYS_SCHEMA = "e97bbee433eaab419f465a5021d0648b2876310cabe9dd47fbd228fe3daf0d7d"
MANIFEST = Path(__file__).with_name("inputs.toml")
SHARED = "packages/sayu_loader/sayu/"


def source_files(target, root=ROOT):
    """Map archive member names to bytes. The same policy applies to both archives."""
    with MANIFEST.open("rb") as stream:
        inputs = tomllib.load(stream)
    if target not in {"host", "worker"}:
        raise ValueError(f"unknown bundle: {target}")
    prefix = "worker/" if target == "worker" else ""
    paths = [(name, prefix + name) for name in inputs[target]]
    for name in inputs["shared"]:
        paths.append((name if prefix else SHARED + name, SHARED + name))

    root = root.resolve(strict=True)
    files = {}
    seen = set()
    for member, source in paths:
        if not safe_name(member) or member.casefold() in seen:
            raise ValueError(f"invalid or duplicate {target} member: {member}")
        seen.add(member.casefold())
        path = root / source
        if path.resolve(strict=True) != path:
            raise ValueError(f"redirected build input: {source}")
        data = path.read_bytes()
        # Only normalize our text sources. Plugin snapshots, native inputs and
        # binary assets have separate byte identities.
        if path.suffix in {".py", ".json", ".yaml", ".txt"} or member == "LICENSE":
            data = data.replace(b"\r\n", b"\n")
        files[member] = data
    return files


def verify_models(files):
    manifest = "".join(
        f"{name} {sha256(raw).hexdigest()}\n" for name, raw in sorted(files.items())
    )
    if sha256(manifest.encode()).hexdigest() != MYS_SCHEMA:
        raise ValueError("MysApi result model declarations differ from the pinned tree")


def worker_sources(root=ROOT):
    """Check the pinned declarations before adding any generated code."""
    files = source_files("worker", root)
    if sha256(files[MYS_API_PATH]).hexdigest() != MYS_API_SHA256:
        raise ValueError("pinned native endpoint declarations differ")
    prefix = "plugin_mys_schema/models/"
    verify_models(
        {
            name.removeprefix(prefix): data
            for name, data in files.items()
            if name.startswith(prefix)
        }
    )
    # Only execute pinned declarative defaults when publishing config objects.
    templates = sorted(
        name for name in files if name.startswith("plugin_setting_templates/")
    )
    template_identity = b"".join(
        name.split("/")[-1].encode() + b"\0" + files[name] for name in templates
    )
    if (
        sha256(template_identity).hexdigest()
        != "ad91a6e5fd61ed9ce0104490f9636699fa3710537002b14d6e1b1eb594d24bc9"
    ):
        raise ValueError("pinned plugin setting declarations differ")
    return files
