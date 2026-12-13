"""Current native comparison pin. Older receipts keep their original oracle."""

from pathlib import Path

COMMIT = "66095097a4ff6d8f92d47840d70c241dc49f408e"
MANIFEST_BLOBS = 1578
SOURCE_INDEX = "3278c6a7c56c86f2f8d4ee0d74a421a07efc4cef5f35965575d4f957d092e83a"
MANIFEST = "8b498180b14889c938f78c7d9025bcbc539ee6fa0bf0a29a3510ad4763c189a2"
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
