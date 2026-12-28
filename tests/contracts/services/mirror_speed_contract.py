"""Compare the native and worker download_core APIs with in-memory HTTP responses."""

import asyncio
from collections import Counter
from importlib import reload
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
from time import sleep
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import REFERENCE, copy_reference
from contracts.support.native_contract import ROOT, offline


async def observe(native, case):
    import httpx2
    from plugin_resource_mirror import DEFAULT_MIRRORS

    calls = []
    entered, release = Event(), Event()
    slow, winner = DEFAULT_MIRRORS[-2:]

    def response(base):
        if base == DEFAULT_MIRRORS[0]:
            raise httpx2.ConnectError("unavailable")
        if base == DEFAULT_MIRRORS[1]:
            return httpx2.Response(200, text="not an autoindex")
        if base in (winner, slow) and case != "empty":
            return httpx2.Response(200, text="Index of /")
        return httpx2.Response(503)

    def record(url):
        base = str(url).removesuffix("/")
        calls.append(base)
        if base == winner and not entered.is_set():
            entered.set()
            return base, True
        return base, False

    def sync_get(client, url):
        base, first = record(url)
        if (first or base == slow) and not release.wait(10):
            raise TimeoutError()
        if base == slow:
            sleep(0.25)
        return response(base)

    async def async_get(request):
        base, first = record(request.url)
        if first or base == slow:
            await asyncio.to_thread(release.wait, 10)
        if base == slow:
            await asyncio.sleep(0.25)
        return response(base)

    if native:
        from gsuid_core.utils.download_resource import download_core

        core = reload(download_core)
    else:
        from plugin_downloads import install_downloads
        from sayu_compat import package

        install_downloads(package, Path.cwd(), transport=httpx2.MockTransport(async_get))
        from gsuid_core.utils.download_resource import download_core as core

    assert not core.NOW_SPEED_TEST and (core.global_tag, core.global_url) == ("", "")
    with patch.object(httpx2.Client, "get", sync_get):
        leader = asyncio.create_task(core.check_speed())
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            assert core.NOW_SPEED_TEST and (core.global_tag, core.global_url) == ("", "")
            waiters = [asyncio.create_task(core.check_speed()) for _ in range(4)]
            await asyncio.sleep(0)
            assert not any(task.done() for task in waiters)
            if case == "cancel":
                leader.cancel()
                try:
                    await leader
                except asyncio.CancelledError:
                    pass
                else:
                    raise AssertionError("cancelled speed test published a result")
        finally:
            release.set()
        if case != "cancel":
            waiters.append(leader)
        expected = ("", "") if case == "empty" else ("[Elysia]", winner)
        assert await asyncio.gather(*waiters) == [expected] * len(waiters)
        assert not core.NOW_SPEED_TEST and (core.global_tag, core.global_url) == expected
        assert await core.check_speed() == expected
        # Native also probes HTTP nodes. None of those receive a successful response.
        counts = Counter(url for url in calls if url.startswith("https://"))
        if not native:
            assert set(calls) == set(DEFAULT_MIRRORS)
        assert counts[winner] == (2 if case == "cancel" else 1)
        if case != "cancel":
            assert counts == Counter(DEFAULT_MIRRORS)
        custom = await core.find_fastest_url({"inactive": DEFAULT_MIRRORS[1], "custom": winner + "/"})
        assert custom == (("", "") if case == "empty" else ("custom", winner + "/"))
        assert not core.NOW_SPEED_TEST and (core.global_tag, core.global_url) == expected
        assert await core.check_speed() == expected
        try:
            await core.find_fastest_url({})
        except ValueError:
            pass
        else:
            raise AssertionError("empty candidate map accepted")
        return expected, custom


async def compare():
    sys.addaudithook(offline)
    sys.path[:0] = [str(Path.cwd()), str(ROOT / "worker")]
    cases = ("available", "empty", "cancel")
    async with asyncio.timeout(60):
        original = [await observe(True, case) for case in cases]
        actual = [await observe(False, case) for case in cases]
    assert original == actual
    print(dict(zip(cases, actual)))


if __name__ == "__main__":
    if sys.argv[1:] == ["--observe"]:
        asyncio.run(compare())
    else:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            print(copy_reference(REFERENCE, work))
            subprocess.run(
                [sys.executable, "-IB", "-X", "utf8", str(Path(__file__).resolve()), "--observe"],
                cwd=work, check=True, timeout=90,
            )
