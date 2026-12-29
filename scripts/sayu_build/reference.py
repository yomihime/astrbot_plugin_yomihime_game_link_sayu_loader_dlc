"""Read bounded inputs from the pinned GsCore tree without importing it."""

from hashlib import sha256
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import quote
from urllib.request import urlopen

from sayu_build import ROOT
from sayu_build.snapshot import git

COMMIT = "88a124ae57ea728d5d836d22106edc453c500680"
REFERENCE = ROOT / ".sayu-local" / ("gs-" + COMMIT[:8]) / "reference"
REPOSITORY = "https://github.com/Genshin-bots/gsuid_core.git"
BASE = f"https://raw.githubusercontent.com/Genshin-bots/gsuid_core/{COMMIT}/"


def prepare_reference(reference=REFERENCE):
    """Fetch only the pinned revision. Never reset an operator's checkout."""
    if reference.exists():
        if (reference / ".git").exists() and (reference / "gsuid_core").is_dir():
            head = subprocess.check_output(git(reference, "rev-parse", "HEAD"), text=True)
            if head.strip() == COMMIT:
                return
        raise ValueError(f"existing reference is not a checkout of {COMMIT}: {reference}")
    reference.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=reference.parent) as tmp:
        checkout = Path(tmp) / "checkout"
        subprocess.run(["git", "init", "--quiet", str(checkout)], check=True)
        subprocess.run(
            git(checkout, "fetch", "--no-tags", "--depth=1", REPOSITORY, COMMIT),
            check=True,
        )
        subprocess.run(
            git(checkout, "-c", "core.autocrlf=false", "checkout", "--detach", COMMIT),
            check=True,
        )
        checkout.rename(reference)


def read_blob(reference, name, limit):
    """Use an existing checkout exclusively. Callers verify a digest or entire tree."""
    if reference is not None and Path(reference).is_dir():
        stream = (Path(reference) / name).open("rb")
    else:
        stream = urlopen(BASE + quote(name), timeout=30)
    with stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"oversized native input: {name}")
    return data


def verified_source(reference, name, digest, *, limit=120_000):
    data = read_blob(reference, name, limit)
    if sha256(data).hexdigest() != digest:
        raise ValueError(f"native source checksum mismatch: {name}")
    return data
