"""Current native comparison pin. Older receipts keep their original oracle."""

from pathlib import Path

COMMIT = "167b37c9b27d79baca419bbf812cb92726524317"
MANIFEST_BLOBS = 1587
SOURCE_INDEX = "1d1383f33660696e8a57a1e5a90d1ec9c605d18e28fcb6aea6fe94ccac71d20c"
MANIFEST = "a2ded01faa90a408303b7032f217224ffc03d8bf6db82671b878abf7f0a69db2"
REFERENCE = Path(__file__).resolve().parents[1] / ".sayu-local" / ("gs-" + COMMIT[:8]) / "reference"


def copy_reference(reference, work):
    from native_contract import copy_reference as copy_verified

    return copy_verified(reference, work, commit=COMMIT, manifest_digest=MANIFEST)


def verified_cases(raw, profile):
    """Reject receipts from a different oracle or upstream checkout."""
    import json

    lock = json.loads((Path(__file__).resolve().parents[1] / "profiles/lock.json").read_bytes())[profile]
    data = json.loads(raw)
    if (data["reference"] != COMMIT or data["commit"] != lock["commit"]
            or data["snapshot"] != lock["snapshot_sha256"]
            or data["verified_blobs"] != MANIFEST_BLOBS or data["manifest_blobs"] != MANIFEST_BLOBS):
        raise ValueError("native receipt does not match the pinned reference and plugin")
    return data["cases"]
