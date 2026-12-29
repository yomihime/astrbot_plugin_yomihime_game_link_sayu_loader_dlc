"""Verify the pinned native checkout and bind receipts to the selected reference and plugin."""

import ast
from hashlib import sha256
import json
from pathlib import Path

from sayu_build.reference import COMMIT, REFERENCE as REFERENCE

LEGACY_BLOBS = 1592
MANIFEST_BLOBS = 1629
SOURCE_INDEX = "2d47c70264e3717a016353fad376959a88d2847009cc4bd9727c06cbae1351a5"
MANIFEST = "62581b271ec02c5d132917dbcedae92d3140bbc8eb61b445f2aac83d904404d8"


def copy_reference(reference, work):
    from contracts.support.native_contract import copy_reference as copy_verified

    return copy_verified(
        reference, work, commit=COMMIT, manifest_digest=MANIFEST, with_sdk=True
    )


def select_reference(current):
    """Resolve the checkout and verifier together so labels cannot select just one."""
    if current:
        return COMMIT, REFERENCE, copy_reference
    from contracts.support import native_contract as legacy

    return legacy.REFERENCE_COMMIT, legacy.ROOT / ".sayu-local/reference", legacy.copy_reference


def verify_source(data, snapshot, *, current):
    """Check the full reference and snapshot even for probes without a plugin commit."""
    from contracts.support.native_contract import REFERENCE_COMMIT

    commit, count = (COMMIT, MANIFEST_BLOBS) if current else (REFERENCE_COMMIT, LEGACY_BLOBS)
    if (
        data["reference"] != commit
        or data["snapshot"] != snapshot
        or data["verified_blobs"] != count
        or data["manifest_blobs"] != count
    ):
        raise ValueError("native receipt does not match the pinned reference and plugin")


def verified_receipt(raw, profile, *, current):
    lock = json.loads(
        (Path(__file__).resolve().parents[3] / "profiles/lock.json").read_bytes()
    )[profile]
    data = json.loads(raw)
    verify_source(data, lock["snapshot_sha256"], current=current)
    if data["commit"] != lock["commit"]:
        raise ValueError("native receipt does not match the pinned reference and plugin")
    return data


def verified_cases(raw, profile):
    return verified_receipt(raw, profile, current=True)["cases"]


def database_declarations(name):
    """Read the same pinned native SQL declarations for model and engine tests."""
    digests = {
        "base_models": "91bf12e21616c91395ec7394e01c3f095dbc845e09b7972476d2f33c0ca018f8",
        "bind": "10ee31f56ce6e070d66b798468e956cf81b08add37c53b89cb1b305be177dc59",
        "models": "4cbcd3da0c1f5d97e2647f3a47aa364d83b9e6711ad33c48fe79158e91a5bf11",
    }
    data = (REFERENCE / "gsuid_core/utils/database" / (name + ".py")).read_bytes()
    if sha256(data).hexdigest() != digests[name]:
        raise ValueError(f"unexpected native database source: {name}")
    return ast.parse(data).body
