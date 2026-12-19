"""Current native comparison pin. Older receipts keep their original oracle."""

from pathlib import Path

COMMIT = "dc76579f125cbca3a93a7c6b339d339b90d2a85b"
MANIFEST_BLOBS = 1579
SOURCE_INDEX = "4bce23b94062a0cbc61e4f22bc75b19b921c2bd902b36c85cfb0b5c23658b047"
MANIFEST = "5ef91fda099bf3afe684e715923e20b88e8b935a460661997cb9a943de4e6717"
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
