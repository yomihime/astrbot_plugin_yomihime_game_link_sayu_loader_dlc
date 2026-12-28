"""Publish complete build outputs without disturbing the previous selection."""

from contextlib import contextmanager
from pathlib import Path
import tempfile


@contextmanager
def pending_file(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=directory, suffix=".tmp", delete=False
    ) as stream:
        path = Path(stream.name)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def publish_bytes(target, data):
    with pending_file(target.parent) as pending:
        pending.write_bytes(data)
        pending.replace(target)
