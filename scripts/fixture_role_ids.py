"""Deterministic mainland-shaped role IDs for isolated contract tests."""

from hashlib import sha256
from uuid import UUID


def _role(slot):
    # Disjoint numeric ranges keep the actors distinct across both runners.
    digest = sha256(f"sayu-contract/role/v1/{slot}".encode("ascii")).digest()
    return f"1{slot}{int.from_bytes(digest[:4], 'big') % 10_000_000:07d}"


PRIMARY_ROLE = _role(0)
OTHER_ROLE = _role(1)
RAIL_ROLE = _role(2)
OTHER_OWNER_ROLE = _role(3)
SECOND_BINDING_ROLE = _role(4)

# Inert values in the device registry format accepted by the loopback issuer.
NOTE_DEVICE = str(UUID(bytes=sha256(b"note-device").digest()[:16], version=4))
NOTE_FP = sha256(b"note-profile").hexdigest()[:13]
NOTE_PROFILE = "Fixture/ExampleModel/ExampleOS/Build.Sample"
