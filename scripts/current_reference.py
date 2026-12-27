"""Current native comparison pin. Older receipts keep their original oracle."""

from pathlib import Path

COMMIT = "88a124ae57ea728d5d836d22106edc453c500680"
MANIFEST_BLOBS = 1629
SOURCE_INDEX = "2d47c70264e3717a016353fad376959a88d2847009cc4bd9727c06cbae1351a5"
MANIFEST = "62581b271ec02c5d132917dbcedae92d3140bbc8eb61b445f2aac83d904404d8"
REFERENCE = Path(__file__).resolve().parents[1] / ".sayu-local" / ("gs-" + COMMIT[:8]) / "reference"


def copy_reference(reference, work):
    from native_contract import copy_reference as copy_verified

    return copy_verified(reference, work, commit=COMMIT, manifest_digest=MANIFEST, with_sdk=True)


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
