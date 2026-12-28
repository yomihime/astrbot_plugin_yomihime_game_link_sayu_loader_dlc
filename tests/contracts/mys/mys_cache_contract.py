"""Compare the public cache decorator with the pinned native module."""

import argparse
import asyncio
from base64 import b64encode
import hashlib
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import COMMIT, REFERENCE, copy_reference
from contracts.support.native_contract import ROOT, offline


async def exercise(decorator, root):
    from PIL import Image
    from gsuid_core.utils.cache import CACHE, IMAGE_CACHE
    from gsuid_core.data_store import get_res_path

    out = {}
    assert IMAGE_CACHE == get_res_path("IMAGE_CACHE")
    calls = {}
    image = Image.new("RGB", (7, 3), (31, 202, 17))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    raw = buffer.getvalue()
    path = root / "sample.png"
    path.write_bytes(raw)
    values = {
        "dict": {"a": 1},
        "zero": 0,
        "error_code": -51,
        "none": None,
        "bytes": raw,
        "encoded": "base64://" + b64encode(raw).decode(),
        "image": image,
        "path": path,
    }

    def get(mode, key, *args, **kwargs):
        index = (mode, key)
        calls[index] = calls.get(index, 0) + 1
        if key == "exception":
            raise ValueError("fixture exception")
        return values[key]

    @decorator(60)
    def sync(key, *args, **kwargs):
        return get("sync", key, *args, **kwargs)

    @decorator(60)
    async def coro(key, *args, **kwargs):
        return get("async", key, *args, **kwargs)

    @decorator(-1)
    def expired(key):
        return get("expired", key)

    def encode(v):
        if isinstance(v, Image.Image):
            return ["image", hashlib.sha256(v.tobytes()).hexdigest()]
        if isinstance(v, (str, bytes, Path)):
            if isinstance(v, Path):
                return ["path", v.name]
            return [
                type(v).__name__,
                hashlib.sha256(v.encode() if isinstance(v, str) else v).hexdigest(),
            ]
        return v

    for mode, fn in (("sync", sync), ("async", coro)):
        for label in [*values, "exception"]:
            results = []
            for arg in ({"a": 1, "b": 2}, {"b": 2, "a": 1}):
                try:
                    result = fn(label, arg, marker=[1, 2])
                    if mode == "async":
                        result = await result
                    results.append(encode(result))
                except Exception as exc:
                    results.append([type(exc).__name__, str(exc)])
            out[f"{mode}/{label}"] = {"calls": calls[(mode, label)], "values": results}
    out["expired"] = [expired("dict"), expired("dict"), calls[("expired", "dict")]]
    # Advance only the decorator's clock. The first operation outlives its TTL,
    # and the second is read exactly at expiry and then one tick beyond it.
    for mode in ("sync", "async"):
        now = 64_000_000_000
        calls_inside = 0

        def run():
            nonlocal calls_inside, now
            calls_inside += 1
            if calls_inside == 1:
                now += 11
            return calls_inside

        @decorator(10)
        def slow_sync(key):
            return run()

        @decorator(10)
        async def slow_async(key):
            return run()

        clock = SimpleNamespace(time=lambda: now, monotonic=lambda: now)
        observed = []
        with patch.object(sys.modules[decorator.__module__], "time", clock):
            for delay in (0, 0, 10, 1):
                now += delay
                key = f"duration-{mode}"
                value = slow_sync(key) if mode == "sync" else await slow_async(key)
                observed.append(value)
        assert observed == [1, 2, 2, 3], (mode, observed)
        out[f"{mode}/duration"] = observed
    CACHE.clear()
    now = 17.0

    @decorator(10)
    async def entry(label):
        return f"{label}-{now}"

    with patch.object(sys.modules[decorator.__module__], "time", clock):
        results = [await entry("first"), await entry("second")]
        assert list(CACHE) == [17.0] and len(CACHE[17.0]) == 2
        bucket = CACHE[17.0]
        key = next(key for key in bucket if bucket[key] == results[0])
        bucket[key] = "modified"
        now += 10
        results.append(await entry("first"))
        del CACHE[17.0]
        results.append(await entry("first"))
        now += 11
        results.append(await entry("first"))
        assert list(CACHE) == [38.0]
        CACHE.clear()
        assert not CACHE
        now += 1
        results.append(await entry("first"))
    assert results == ["first-17.0", "second-17.0", "modified", "first-27.0", "first-38.0", "first-39.0"]
    out["buckets"] = results
    visible = []

    @decorator(1)
    def short_lived(fail):
        visible.append(list(CACHE))
        if fail:
            raise RuntimeError("callback failed")

    now += 2
    with patch.object(sys.modules[decorator.__module__], "time", clock):
        try:
            short_lived(True)
        except RuntimeError:
            visible.append(list(CACHE))
        assert short_lived(False) is None
        visible.append(list(CACHE))
    assert visible == [[39.0], [39.0], [39.0], []]
    out["expiry_after_callback"] = visible
    return out


async def observe(work, archive):
    sys.addaudithook(offline)
    if archive is None:
        sys.path.insert(0, str(work))
        from gsuid_core.utils.cache import gs_cache

        return await exercise(gs_cache, work)
    sys.path.insert(0, str(archive))
    import sayu_compat
    from plugin_bindings import binding_scope
    from plugin_mys import Account, account_scope
    from plugin_mys_cache import cache_decorator, install_cache
    from port_errors import Unsupported

    data = work / "loader"
    data.mkdir()
    sayu_compat.install("cache_contract", "cc", data, source_root=work)
    install_cache(sayu_compat.package)
    from gsuid_core.utils.cache import CACHE, gs_cache as worker_cache

    with binding_scope("actor", "adapter", True, writable=True):
        actual = await exercise(worker_cache, data)
        CACHE.clear()
        count = 0

        @worker_cache()
        def protected(key):
            nonlocal count
            count += 1
            return count

        private_token = "fixture-cookie-do-not-persist"
        if (protected(private_token), protected(private_token)) != (1, 1):
            raise AssertionError("same lease cache miss")
        borrowed = next(iter(CACHE.values()))
        assert list(borrowed.values()) == [1]
        assert all(private_token not in key for key in borrowed)

        def denied(call):
            try:
                call()
            except Unsupported:
                return
            raise AssertionError("cache operation escaped its lease")

        async def child():
            assert not CACHE
            CACHE.clear()
            denied(borrowed.clear)
            denied(lambda: CACHE.__setitem__(1.0, {"sample": 2}))

        await asyncio.create_task(child())
        assert protected(private_token) == 1
        with account_scope("gs", Account("1", private_token)):
            assert not CACHE
            denied(borrowed.copy)

            @cache_decorator()
            def internal():
                return object()

            private = internal()
            assert not CACHE
            CACHE[5.0] = {"sample": 1}
            assert dict(CACHE) == {5.0: {"sample": 1}}
            CACHE.clear()
            assert internal() is private
        assert protected(private_token) == 1
        with binding_scope("another", "adapter", True):
            assert not CACHE
            if protected(private_token) != 2:
                raise AssertionError("cache crossed owners")
        with binding_scope("actor", "adapter", False):
            if (protected(private_token), protected(private_token)) != (3, 4):
                raise AssertionError("unverified context reused private records")
        delayed = worker_cache()

        @worker_cache()
        async def suspended():
            await asyncio.sleep(0)
            return "stale"

        async def retire():
            sys.modules["gsuid_core.app_life"].retired = True

        task = asyncio.create_task(retire())
        try:
            await suspended()
        except Unsupported:
            pass
        else:
            raise AssertionError("retired cache miss returned a result")
        await task
    sayu_compat.install("cache_contract", "cc", data, source_root=work)
    install_cache(sayu_compat.package)
    from gsuid_core.utils.cache import gs_cache as fresh

    with binding_scope("actor", "adapter", True):
        for call in (worker_cache, lambda: delayed(lambda: 1), lambda: protected(private_token),
                     CACHE.clear, lambda: len(CACHE), borrowed.copy):
            denied(call)
        assert count == 4 and fresh()(lambda: 5)() == 5
    if any(private_token in str(path) for path in data.rglob("*")):
        raise AssertionError("raw private arguments persisted in a cache path")
    return actual


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf8")
    sys.stderr.reconfigure(encoding="utf8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--side", choices=("native", "loader"), help=argparse.SUPPRESS)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--worker-sha256")
    args = parser.parse_args()
    if (args.worker is None) != (args.worker_sha256 is None):
        parser.error("--worker and --worker-sha256 must be provided together")
    if args.worker is None:
        from build_local import worker_archive

        spec = json.loads((ROOT / "profiles/lock.json").read_bytes())["genshin"]
        blob = worker_archive(spec)
    else:
        blob = args.worker.read_bytes()
        if hashlib.sha256(blob).hexdigest() != args.worker_sha256:
            parser.error("worker SHA-256 differs from the requested candidate")
    if args.side:
        result = asyncio.run(observe(Path.cwd(), args.worker if args.side == "loader" else None))
        args.output.write_text(json.dumps(result), "utf8")
        sys.exit(0)
    digest = hashlib.sha256(blob).hexdigest()
    runs = {}
    with tempfile.TemporaryDirectory(prefix="sayu-cache-") as tmp:
        work = Path(tmp)
        verified = copy_reference(args.reference, work / "native")
        archive = work / "worker.pyz"
        archive.write_bytes(blob)
        (work / "loader").mkdir()
        for side, python in (("native", sys.executable), ("loader", args.loader_python.resolve())):
            output = work / (side + ".json")
            subprocess.run([python, "-IB", "-X", "utf8", __file__, "--side", side,
                            "--worker", archive, "--worker-sha256", digest, "--output", output],
                           cwd=work / side, check=True, timeout=120)
            runs[side] = json.loads(output.read_bytes())
    result = runs["loader"]
    assert result == runs["native"], [key for key, value in result.items() if runs["native"].get(key) != value]
    evidence = {
        "reference": COMMIT,
        **verified,
        "worker_sha256": digest,
        "cases": result,
        "retired_cache_denied": True,
        "differences": [
            "worker caches per active owner/credential lease",
            "worker holds image entries in memory; raw arguments are never paths",
            "function caches remain separate even when signatures collide",
            "public timestamp buckets use opaque function-specific keys and exclude internal transport data",
        ],
    }
    if args.output:
        args.output.write_text(json.dumps(evidence, indent=2), encoding="utf8")
    print(f"Matched {len(result)} native cache cases and confirmed owner isolation.")
