"""Current native comparison pin. Older receipts keep their original oracle."""

from pathlib import Path

COMMIT = "c6d31c1b594718ed3934ca0c1508093e17b5811d"
MANIFEST_BLOBS = 1578
SOURCE_INDEX = "238c9e5611dd4d03298b5c27e5941d511274d63fde8808e40a42800ed9284cd7"
MANIFEST = "dd794e4fb959a1c78ea2f249163309c94b910cd644c54f5c46d7d16587744cdb"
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
