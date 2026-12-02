"""Deterministic mainland-shaped role IDs for isolated contract tests."""

from hashlib import sha256


def _role(slot):
    # Disjoint numeric ranges keep the actors distinct across both runners.
    digest = sha256(f"sayu-contract/role/v1/{slot}".encode("ascii")).digest()
    return f"1{slot}{int.from_bytes(digest[:4], 'big') % 10_000_000:07d}"


PRIMARY_ROLE = _role(0)
OTHER_ROLE = _role(1)
RAIL_ROLE = _role(2)
OTHER_OWNER_ROLE = _role(3)
SECOND_BINDING_ROLE = _role(4)
