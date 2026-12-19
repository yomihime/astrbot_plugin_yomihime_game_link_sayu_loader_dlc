"""Read an authorized static Nginx mirror into a single profile."""

import asyncio
from collections import Counter, deque
from dataclasses import dataclass, field
from hashlib import sha256
from http.client import HTTPException, IncompleteRead
import ssl
from time import monotonic
from html.parser import HTMLParser
import json
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import Dict, Optional
from urllib.parse import quote, unquote, urlsplit

from port_errors import OfflineNetwork, StartupTransferLimit, Unsupported

# HTTPS entries in the pinned native gsuid_core/utils/download_resource/download_core.py.
# The other native speed-test entries use plain HTTP.
_DEFAULT_NODES = (
    ("[Azure SG]", "https://sg-2.qxqx.cf"),
    ("[Oracle KR]", "https://kr.qxqx.cf"),
    ("[Oracle JP]", "https://jp.qxqx.cf"),
    ("[TakeyaYuki]", "https://gscore.focalors.com"),
    ("[Elysia]", "https://silverwing.elysia.beauty"),
)
DEFAULT_MIRRORS = tuple(url for _, url in _DEFAULT_NODES)


def segment(name):
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 195
        or name in (".", "..")
        or any(ord(c) < 32 or c in '<>:"/\\|?*' for c in name)
        or name[-1] in " ."
        or PureWindowsPath(name).is_reserved()
    ):
        raise Unsupported("invalid resource mirror path")
    return name


async def settle_thread(operation, *args, **kwargs):
    task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


class _Index(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.inside = False
        self.done = False
        self.link = None
        self.rows = []
        self.listing = False
        self.entries = []

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        if tag == "pre":
            self.inside = self.listing = True
        if self.inside and tag == "a":
            self._finish()
            self.link = dict(attrs).get("href")

    def handle_endtag(self, tag):
        if self.inside and tag == "pre":
            self._finish()
            self.done = True
            self.inside = False

    def handle_data(self, data):
        if self.inside and self.link is not None:
            self.rows.append(data)

    def _finish(self):
        if self.link and self.link != "../":
            fields = "".join(self.rows).strip().split()
            if fields:
                self.entries.append((self.link, fields[-1]))
        self.link = None
        self.rows = []


class _CapacityLimit(Unsupported):
    """A terminal bound on a single original request."""


@dataclass
class _Batch:
    roots: deque
    prefix: str
    base: str
    requested_roots: int
    destinations: dict = field(default_factory=dict)
    pending: list = field(default_factory=list)
    entries: int = 0
    pages: int = 0
    bytes: int = 0
    failed_reads: int = 0
    published_files: int = 0
    published_bytes: int = 0
    child_pages: int = 0
    finished_roots: int = 0
    state: str = "running"
    reason: str | None = None

    def inventory(self):
        return {
            "state": self.state,
            "reason": self.reason,
            "finished_roots": self.finished_roots,
            "pending_roots": self.requested_roots - self.finished_roots,
            "index_pages": self.pages,
            "child_index_pages": self.child_pages,
            "failed_reads": self.failed_reads,
            "published_files": self.published_files,
            "published_bytes": self.published_bytes,
        }


class Mirror:
    def __init__(self, port, bases, owner):
        self.port = port
        self.bases = tuple(bases)
        self.owner = owner

        self.counts = Counter()
        self.failures = deque(maxlen=256)
        self.bytes_written = 0
        self.omitted_failures = 0
        self._selection_lock = asyncio.Lock()
        self._selected = None
        self._speed_result = None
        self._short_budget = None
        self._core = SimpleNamespace()
        self._active = port._active
        self.batches = deque(maxlen=32)
        self.batch_outcomes = Counter()
        self.startup_outcomes = Counter()
        self.demand = None

    def install(self, core):
        self._core = core
        core.global_tag, core.global_url = "", ""
        core.NOW_SPEED_TEST = False
        core.find_fastest_url = self.find_fastest_url
        core.check_speed = self.check_speed
        core.download_atag_file = self.download_atag_file
        core.download_all_file = self.download_all_file

    def diagnostics(self):
        return {
            "counts": dict(self.counts),
            "bytes_written": self.bytes_written,
            "failures": list(self.failures),
            "omitted_failures": self.omitted_failures,
            "batches": list(self.batches),
            "batch_outcomes": dict(self.batch_outcomes),
            "startup_outcomes": dict(self.startup_outcomes),
            "on_demand": self.demand.diagnostics() if self.demand is not None else {},
        }

    def _failed(self, stage, url, reason, status=None):
        address = urlsplit(url)
        entry = {
            "stage": stage,
            "origin": address.hostname or "",
            "item_sha256": sha256(address.path.encode()).hexdigest(),
            "reason": reason,
        }
        if status is not None:
            entry["status"] = status
        self.counts[reason] += 1
        if len(self.failures) == self.failures.maxlen:
            self.omitted_failures += 1
        self.failures.append(entry)

    async def _resource(self, stage, url, limit):
        from httpx2 import RequestError

        self._active()
        try:
            code, data = await self.port._read(url, limit=limit)
        except OfflineNetwork:
            self._failed(stage, url, "offline")
            return None
        except (PermissionError, ssl.SSLError, Unsupported, IncompleteRead) as exc:
            self._failed(stage, url, type(exc).__name__)
            raise
        except (OSError, HTTPException, RequestError) as exc:
            cause = exc.__cause__
            while cause is not None:
                if isinstance(
                    cause, (PermissionError, ssl.SSLError, Unsupported, IncompleteRead)
                ):
                    self._failed(stage, url, type(cause).__name__)
                    raise cause
                cause = cause.__cause__
            self._failed(stage, url, "unreachable")
            return None
        self._active()
        if code in (401, 403, 407):
            self._failed(stage, url, "http_denied", code)
            raise PermissionError("static resource request was denied")
        if code != 200:
            self._failed(stage, url, "http_error", code)
            return None
        return data

    async def _probe(self, base):
        start = monotonic()
        try:
            data = await asyncio.wait_for(
                self._resource("probe", base + "/", 256 * 1024), timeout=8
            )
        except TimeoutError:
            self._failed("probe", base + "/", "unreachable")
            return None
        if data is None:
            return None
        if b"Index of /" not in data:
            self._failed("probe", base + "/", "no_index")
            return None
        return monotonic() - start

    async def find_fastest_url(self, urls: Dict[str, str]):
        self._active()
        if not urls:
            # Native constructs a thread pool with len(urls) workers.
            raise ValueError("at least one mirror is required")
        candidates = {}
        for tag, url in urls.items():
            base = url.removesuffix("/") if type(url) is str else None
            if base not in (*DEFAULT_MIRRORS, *self.bases):
                self._failed("authorization", "", "origin_denied")
                raise Unsupported("unapproved resource mirror")
            # Probe each authorized root once, preserving the caller's labels.
            candidates.setdefault(base, (tag, url))
        rows = await asyncio.gather(
            *(self._probe(base) for base in candidates), return_exceptions=True
        )
        # One healthy mirror cannot mask an authorization or integrity error.
        for row in rows:
            if isinstance(row, BaseException) and not isinstance(row, StartupTransferLimit):
                raise row
        for row in rows:
            if isinstance(row, StartupTransferLimit):
                raise row
        usable = ((elapsed, node) for elapsed, node in zip(rows, candidates.values()) if elapsed is not None)
        return min(usable, key=lambda item: item[0], default=(None, ("", "")))[1]

    async def check_speed(self) -> tuple[str, str]:
        from resource_broker import CLIENT

        async with self._selection_lock:
            self._active()
            budget = CLIENT.budget if CLIENT is not None else None
            if self._speed_result is None or (
                self._short_budget is not None and self._short_budget is not budget
            ):
                # Publish only after success. A failed or cancelled leader
                # releases the lock so the next caller can retry.
                self._core.NOW_SPEED_TEST = True
                try:
                    result = await self.find_fastest_url(dict(_DEFAULT_NODES))
                finally:
                    self._core.NOW_SPEED_TEST = False
                self._core.global_tag, self._core.global_url = result
                self._selected = result[1] or None
                self._speed_result = result
                # A startup-only deadline can be shorter than a normal probe.
                self._short_budget = None if self._selected else budget
            return self._speed_result

    async def _default(self):
        await self.check_speed()
        return self._selected

    def _check_index(self, url):
        from resource_broker import allowed

        if (
            self.port.profile is not None
            and allowed(url, self.port.profile)[0] != "index"
        ):
            raise Unsupported("undeclared resource index")

    async def download_atag_file(
        self,
        PLUGIN_RES: str,
        endpoint: str,
        EPATH_MAP: Dict[str, Path],
        client,
        TAG: str,
        plugin_name: str,
    ):
        """Sync a single approved index, including the native immediate-child form."""
        from httpx import AsyncClient as LegacyClient
        from httpx2 import AsyncClient
        from resource_broker import CLIENT

        self._active()
        # A caller's session must never supply headers, redirects, auth or a
        # network transport. Use only the worker broker or the test transport.
        if not isinstance(client, (AsyncClient, LegacyClient)) or client.is_closed:
            raise Unsupported("an open resource client is required")
        if self.port.transport is None and CLIENT is None:
            raise Unsupported("single-index download requires the resource broker")
        owner = segment(self.owner)
        base = next(
            (
                root
                for root in (*DEFAULT_MIRRORS, *self.bases)
                if PLUGIN_RES in (root + "/" + owner, root + "/" + quote(owner))
            ),
            None,
        )
        if base is None or plugin_name != owner:
            raise Unsupported("unapproved resource mirror or namespace")
        if not isinstance(endpoint, str) or endpoint.startswith("/"):
            raise Unsupported("invalid mirror endpoint")
        route = endpoint.removesuffix("/")
        encoded = "/".join(quote(segment(part)) for part in route.split("/"))
        self._check_index(f"{base}/{quote(owner)}/{encoded}/")
        if endpoint in EPATH_MAP:
            folder = EPATH_MAP[endpoint]
        else:
            parent, sep, leaf = route.rpartition("/")
            if not sep:
                raise Unsupported("unmapped resource index")
            if parent not in EPATH_MAP:
                return
            folder = self.port.directory(EPATH_MAP[parent]) / leaf
        await self._sync(plugin_name, {route: folder}, base, EPATH_MAP)

    async def download_all_file(
        self,
        plugin_name: str,
        EPATH_MAP: Dict[str, Path],
        URL: Optional[str] = None,
        TAG: Optional[str] = None,
    ):
        await self._sync(plugin_name, EPATH_MAP, URL, EPATH_MAP)

    async def _sync(self, plugin_name, roots, origin, destinations):
        from resource_broker import CLIENT, transfer_window

        self._active()
        base = (origin or "").rstrip("/")
        prefix = "/" + quote(segment(self.owner)) + "/"
        startup = CLIENT is not None and CLIENT.budget is not None
        batch = _Batch(deque(), prefix, base, len(roots))
        try:
            if len(destinations) > 64:
                raise _CapacityLimit("root_limit")
            # A direct index call visits only one root, but its recursive
            # children can still have explicit paths in the original mapping.
            batch.destinations = dict(destinations)
            endpoints = self._endpoints(plugin_name, roots, base)
            batch.roots.extend(endpoints)
            if self.demand is not None:
                self.demand.declare(endpoints, base)
            with transfer_window() as deadline:
                async with asyncio.timeout(45):
                    await self._run(batch, deadline)
            batch.state = "soft_failures" if batch.failed_reads else "completed"
        except StartupTransferLimit:
            batch.state, batch.reason = "limited", "startup_budget_exhausted"
            self._failed("batch", prefix, batch.reason)
            for route, _ in batch.roots:
                self._failed(
                    "index",
                    (batch.base or "") + prefix + route + "/",
                    "startup_incomplete",
                )
            raise
        except TimeoutError as exc:
            batch.state, batch.reason = "limited", "deadline_exceeded"
            self._failed("batch", prefix, batch.reason)
            raise Unsupported(
                "resource synchronization exceeded its time limit"
            ) from exc
        except _CapacityLimit as exc:
            batch.state, batch.reason = "limited", str(exc)
            self._failed("batch", prefix, batch.reason)
            raise
        except asyncio.CancelledError:
            batch.state = "cancelled"
            raise
        except Exception as exc:
            batch.state, batch.reason = "failed", type(exc).__name__
            self._failed("batch", prefix, batch.reason)
            raise
        finally:
            # Store only the bounded terminal report. The original caller owns
            # all file writes; no pending index entries escape this await.
            self.batches.append({"startup": startup, **batch.inventory()})
            self.batch_outcomes[batch.state] += 1
            if startup:
                self.startup_outcomes[batch.reason or batch.state] += 1

    def _endpoints(self, plugin_name, EPATH_MAP, base):
        if plugin_name != self.owner:
            self._failed("authorization", "", "namespace_denied")
            raise Unsupported("mirror namespace outside profile")
        if base and base not in (*DEFAULT_MIRRORS, *self.bases):
            self._failed("authorization", "", "origin_denied")
            raise Unsupported("unapproved resource mirror")
        # All automatic mirrors share the same directory grants. Validate the
        # route before speed probes, then check the selected URL in _index.
        origin = base or DEFAULT_MIRRORS[0]
        endpoints = []
        for endpoint, folder in EPATH_MAP.items():
            try:
                path = self.port.directory(folder)
                if (
                    not isinstance(endpoint, str)
                    or not endpoint
                    or endpoint.startswith("/")
                ):
                    raise Unsupported("invalid mirror endpoint")
                route = "/".join(
                    quote(segment(p)) for p in endpoint.removesuffix("/").split("/")
                )
                self._check_index(f"{origin}/{quote(plugin_name)}/{route}/")
                path.mkdir(parents=True, exist_ok=True)
            except (PermissionError, Unsupported, OSError) as exc:
                label = quote(endpoint, safe="") if isinstance(endpoint, str) else ""
                self._failed("directory", "/" + label, type(exc).__name__)
                raise
            endpoints.append((route, path))
        return endpoints

    async def _run(self, batch, deadline):
        if not batch.base:
            batch.base = await self._default()
        if self.demand is not None:
            self.demand.warm_declared()
        while batch.roots:
            route, path = batch.roots[0]
            url = (batch.base or "") + batch.prefix + route + "/"
            if not batch.base:
                self._failed("index", url, "no_available_mirror")
                batch.failed_reads += 1
            else:
                if not batch.pending:
                    batch.pending.append((url, path, 0, None, None))
                while batch.pending:
                    if deadline is not None and monotonic() >= deadline:
                        raise StartupTransferLimit("startup transfer budget exhausted")
                    parent, folder, depth, href, length = batch.pending[-1]
                    folder = self.port.directory(folder)
                    if href is None:
                        children = await self._index(parent, folder, batch, depth)
                        batch.pages += 1
                    else:
                        try:
                            children = await self._entry(
                                parent, folder, batch, depth, href, length
                            )
                        except (
                            PermissionError,
                            ssl.SSLError,
                            Unsupported,
                            ValueError,
                            OSError,
                        ) as exc:
                            self._failed(
                                "entry",
                                parent + quote(href, safe=""),
                                type(exc).__name__,
                            )
                            raise
                        batch.entries += 1
                    batch.pending.pop()
                    if children:
                        batch.pending.extend(reversed(children))
            batch.roots.popleft()
            batch.finished_roots += 1

    async def _index(self, url, folder, batch, depth):
        # Every admitted root owns its first index. Only recursively discovered
        # directories draw on the shared child-page allowance.
        if depth > 3 or (depth and batch.child_pages >= 32):
            raise _CapacityLimit("directory_limit")
        self._active()
        self._check_index(url)
        if depth:
            batch.child_pages += 1
            folder.mkdir(parents=True, exist_ok=True)
        listing = await self._resource("index", url, 256 * 1024)
        if listing is None:
            batch.failed_reads += 1
            return
        page = _Index()
        try:
            page.feed(listing.decode("utf-8"))
        except UnicodeError:
            self._failed("index", url, "invalid_index")
            raise
        page.close()
        if not page.listing:
            self._failed("index", url, "no_index")
            batch.failed_reads += 1
            return
        if not page.done:
            self._failed("index", url, "incomplete_index")
            raise ValueError("incomplete static resource index")
        if len(page.entries) > 1024:
            raise _CapacityLimit("entry_limit")
        return [(url, folder, depth, href, length) for href, length in page.entries]

    async def _entry(self, url, folder, batch, depth, href, length):
        directory = href.endswith("/")
        # Resolve only a plain immediate child. Never request href itself.
        name = segment(unquote(href[:-1] if directory else href))
        child = url + quote(name)
        if batch.entries >= 1024:
            raise _CapacityLimit("entry_limit")
        if directory and length == "-":
            # In the native recursion the child endpoint includes the final
            # slash. An explicit mapping wins over the parent's default path.
            endpoint = unquote(url.removeprefix(batch.base + batch.prefix)) + href
            destination = self.port.directory(
                batch.destinations.get(endpoint, folder / name)
            )
            return [(child + "/", destination, depth + 1, None, None)]
        if directory or not length.isascii() or not length.isdecimal():
            return
        size = int(length)
        target = self.port._file(folder, name, allow_json=True)
        existing = target.is_file()
        if existing and size and target.stat().st_size == size:
            self.counts["unchanged"] += 1
            return
        if size > 8 * 1024 * 1024 or batch.bytes + size > 32 * 1024 * 1024:
            raise _CapacityLimit("byte_limit")
        data = await self._resource("file", child, size)
        batch.bytes += size
        if data is None:
            batch.failed_reads += 1
            return
        if len(data) != size:
            self._failed("file", child, "size_mismatch")
            raise ValueError("incomplete static resource")
        if target.suffix.lower() == ".json":
            json.loads(data)
        else:
            await settle_thread(self.port._image, data)
        # An atomic file publication already in progress must settle before
        # retirement can release the private generation's storage lock.
        write = asyncio.create_task(
            self._publish(target, data, batch, replace=existing)
        )
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            await write
            raise

    async def _publish(self, target, data, batch, *, replace):
        self._active()
        if not await asyncio.to_thread(self.port._write, target, data, replace=replace):
            self.counts["unchanged"] += 1
            return
        self.bytes_written += len(data)
        self.counts["downloaded"] += 1
        batch.published_files += 1
        batch.published_bytes += len(data)
