"""One command's membership comparison format, shared with the private worker."""

from hashlib import sha256


MAX_LISTS = 256
MAX_ENTRIES = 2048


def member_tag(nonce, value):
    # Per-command correlation, not a persistent account identifier. The
    # worker need not send the other names on a list to the host.
    return sha256(f"{nonce}:{value}".encode()).hexdigest()
