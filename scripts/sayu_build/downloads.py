"""Fetch pinned source trees without Git or installing a native Core."""

from contextlib import contextmanager
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from urllib.request import urlopen
from zipfile import ZipFile

from sayu_build.artifacts import pending_file
from sayu_build.reference import COMMIT, REFERENCE
from sayu_build.snapshot import file_digest, safe_name, zip_entry

# Hash file names and uncompressed contents, independent of GitHub's ZIP encoding.
REFERENCE_TREE = "44c1c77c4e4dda436082147dd9e332b755ecc1274ef6984fe57b709b9241c8af"
MAX_BYTES = 256 * 1024 * 1024


@contextmanager
def pinned_tree(repository, commit):
    url = f"https://codeload.github.com/{repository}/zip/{commit}"
    with TemporaryFile() as stream:
        with urlopen(url, timeout=90) as response:
            while block := response.read(512 * 1024):
                if stream.tell() + len(block) > MAX_BYTES:
                    raise ValueError("oversized source archive")
                stream.write(block)
        with ZipFile(stream) as source:
            prefix = f"{repository.split('/')[-1]}-{commit}/"
            members = {}
            seen = set()
            total = 0
            for entry in source.infolist():
                if entry.is_dir():
                    continue
                name = entry.filename.removeprefix(prefix)
                total += entry.file_size
                if (
                    name == entry.filename
                    or not safe_name(name)
                    or name.casefold() in seen
                    or total > MAX_BYTES
                    or len(members) >= 10_000
                    or entry.external_attr >> 28 not in (0, 8)
                ):
                    raise ValueError("invalid source archive")
                seen.add(name.casefold())
                members[name] = entry
            yield source, members


def download_reference(target=REFERENCE):
    """The auto-installer's temporary build tree is never imported as GsCore."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as tmp:
        tree = Path(tmp) / "input"
        digest = hashlib.sha256()
        with pinned_tree("Genshin-bots/gsuid_core", COMMIT) as (source, members):
            for name in sorted(members):
                raw = source.read(members[name])
                checksum = hashlib.sha256(raw).hexdigest()
                digest.update(f"{name}\0{len(raw)}\0{checksum}\n".encode())
                path = tree / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)
        if digest.hexdigest() != REFERENCE_TREE:
            raise ValueError("GsCore input tree differs from the pin")
        tree.rename(target)


def download_sample(spec, runtime):
    """Recreate the same stored ZIP as the Git object reader and check its pin."""
    package, expected = spec["package"], spec["snapshot_sha256"]
    target = runtime / f"{package}-{expected}.zip"
    if target.is_file() and file_digest(target) == expected:
        return target
    with pending_file(runtime) as pending:
        with (
            pinned_tree(spec["repository"], spec["commit"]) as (source, members),
            ZipFile(pending, "w") as dest,
        ):
            for name, entry in members.items():
                dest.writestr(zip_entry(f"{package}/{name}"), source.read(entry))
        if file_digest(pending) != expected:
            raise ValueError("plugin source tree differs from the pin")
        pending.replace(target)
    return target
