"""Read bounded inputs from the pinned GsCore tree without importing it."""

from hashlib import sha256
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen

from sayu_build import ROOT

COMMIT = "88a124ae57ea728d5d836d22106edc453c500680"
REFERENCE = ROOT / ".sayu-local" / ("gs-" + COMMIT[:8]) / "reference"
BASE = f"https://raw.githubusercontent.com/Genshin-bots/gsuid_core/{COMMIT}/"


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
