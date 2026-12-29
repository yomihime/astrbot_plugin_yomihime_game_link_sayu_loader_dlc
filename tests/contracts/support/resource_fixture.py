"""A private mirror, deadline-aware reader and deterministic directory list."""

from collections import Counter
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from plugin_downloads import Downloads
from resource_demand import ResourcePath, ResourceReads, install_read_audit


def resource_snapshot(root, package, files):
    archive = root / "plugin.zip"
    with ZipFile(archive, "w") as source:
        for name, body in files.items():
            source.writestr(name, body)
    return archive, {"package": package, "snapshot_sha256": sha256(archive.read_bytes()).hexdigest()}


def listing(entries):
    return (
        "<pre>"
        + "".join(f'<a href="{n}">{n}</a> time {s}\n' for n, s in entries)
        + "</pre>"
    ).encode()


class DemandFixture:
    @contextmanager
    def mirror(self):
        """Close any pending downloads before another subtest replaces their callbacks."""
        with ExitStack() as stack:
            root = Path(stack.enter_context(TemporaryDirectory())).resolve()
            self.base = "https://fixture.example.org"
            self.index = self.base + "/Fixture/wiki/art/"
            self.port = Downloads(root, plugin="Fixture", bulk_mirrors=(self.base,))
            self.local = ResourcePath(root / "resources/Fixture/published")
            self.profile = SimpleNamespace(
                PACKAGE="Fixture", STATIC_RESOURCE_DIRECTORIES=("wiki/art", "hash")
            )
            self.wire = {}
            self.calls = Counter()
            self.reads = ResourceReads(
                self.port, self.profile, SimpleNamespace(read_before=self.read)
            )
            self.port.mirror.demand = self.reads
            stack.callback(self.reads.join)
            stack.callback(self.reads.close)
            install_read_audit()
            self.mirror_stack = stack
            yield

    def read(self, url, limit, deadline):
        self.calls[url] += 1
        result = self.wire[url]
        if callable(result):
            result = result()
        if isinstance(result, Exception):
            raise result
        return result if isinstance(result, tuple) else (200, [], result)

    async def declare(self, folders=None):
        async def unavailable(url, limit):
            return 404, b""

        with patch.object(self.port, "_read", unavailable):
            await self.port.mirror.download_all_file(
                "Fixture", folders or {"wiki/art": self.local}, URL=self.base
            )
