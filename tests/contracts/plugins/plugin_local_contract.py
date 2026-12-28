"""Compare plugin-local address, counter and Ambr interfaces without a server."""

import argparse
import asyncio
from dataclasses import asdict
from hashlib import sha256
import json
import os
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
from contracts.support.native_contract import offline


def addresses(api):
    from starlette.datastructures import Address, Headers

    rows = [
        ("203.0.113.9", "198.51.100.4", "192.0.2.5"),
        ("::ffff:127.0.0.1", "192.0.2.1, bad, 198.51.100.4, ::1", "192.0.2.5"),
        ("::1", "bad, ::1", "192.0.2.1, ::ffff:192.0.2.5"),
        ("127.0.0.1", "bad", "::1"),
        ("", "198.51.100.4", ""),
    ]
    resolved = [api.resolve_client_ip(*row) for row in rows]
    from_object = []
    for peer, forwarded, real in rows:
        headers = {}
        if forwarded:
            headers["X-Forwarded-For"] = forwarded
        if real:
            headers["X-Real-IP"] = real
        connection = SimpleNamespace(
            client=Address(peer, 1234) if peer else None, headers=Headers(headers)
        )
        from_object.append(api.get_client_ip(connection))
    assert (
        resolved
        == from_object
        == [
            "203.0.113.9",
            "198.51.100.4",
            "192.0.2.5",
            "127.0.0.1",
            "unknown",
        ]
    )
    values = ["", "bad", " ::FFFF:127.0.0.1 ", "2001:0DB8:0::7", "192.0.2.1/24", "::1"]
    return {
        "normalized": [api.normalize_ip(value) for value in values],
        "defaults": sorted(api.trusted_proxy_ips()),
        "trusted": [api.sec_manager.is_trusted(value) for value in values],
        "resolved": resolved,
    }


def counters(api):
    key = "192.0.2.15"
    manager, limiter = api.sec_manager, api.auth_rate_limiter
    assert isinstance(manager, api.SecurityManager) and isinstance(
        limiter, api.AuthRateLimiter
    )
    assert not manager.status
    result = {
        "status": [asdict(api.IPStatus()), asdict(api.IPStatus(2, 22.5))],
        "limits": [
            manager.MAX_RETRIES,
            manager.BAN_DURATION,
            limiter.WINDOW,
            limiter.MAX_ATTEMPTS,
            limiter.MAX_FAILURES,
            limiter.BAN_DURATION,
        ],
    }
    # Replace only the sampled module's clock. No sleeps or global clock changes.
    now = 1000.0
    with patch.object(api, "time", SimpleNamespace(time=lambda: now)):
        states = []
        for _ in range(5):
            manager.record_failure(key)
            states.append([asdict(manager.status[key]), manager.is_banned(key)])
        manager.record_failure(key)
        manager.record_success(key)
        states.append([asdict(manager.status[key]), manager.is_banned(key)])
        assert states[-1] == [{"failed_count": 0, "ban_until": 1900.0}, True]
        result["failures"] = states
        assert not api.SecurityManager().is_banned(key)
        attempts = [limiter.check(key) for _ in range(11)]
        assert attempts == [(True, 0)] * 10 + [(False, 61)]
        now += 59.75
        attempts.extend([limiter.check(key), limiter.check("other")])
        now += 0.25
        attempts.append(limiter.check(key))
        assert attempts[-3:] == [(False, 1), (True, 0), (True, 0)]
        result["window"] = attempts
        left = [limiter.record_failure(key) for _ in range(5)]
        assert left == [4, 3, 2, 1, 0]
        result["remaining"] = left
        blocked = [limiter.check(key), api.AuthRateLimiter().check(key)]
        now = 1900.0
        assert not manager.is_banned(key)
        blocked.append(limiter.check(key))
        now = 1960.0
        blocked.append(limiter.check(key))
        assert blocked == [(False, 901), (True, 0), (False, 61), (True, 0)]
        result["expiry"] = blocked
        for _ in range(5):
            limiter.record_failure(key)
        limiter.record_success(key)
        result["success"] = [limiter.check(key), limiter.record_failure(key)]
    return result


def tables(ambr):
    data = {}
    for name in ("GROW_CURVE_LIST", "WEAPON_GROW_CURVE", "PROP_MAP"):
        value = getattr(ambr, name)
        # Include key types and iteration order, both observable by plugins.
        data[name] = [
            type(value).__name__,
            len(value),
            sha256(repr(value).encode()).hexdigest(),
        ]
    assert [entry[1] for entry in data.values()] == [100, 100, 31]
    return data


async def browser_settings():
    from gsuid_core.utils import playwright_autofix as browser

    results = []
    for setting in ("", "NO", "0", " off ", "False", "on", "1"):
        with patch.dict(os.environ, {browser.ENV_AUTOFIX: setting}):
            results.append(browser.autoinstall_enabled())
    # The AI gate is closed, so even the enabled policy must not start
    # a driver, attempt installation, or open a network connection.
    with patch.dict(os.environ, {browser.ENV_AUTOFIX: "on"}):
        assert await browser.ensure_chromium() is None
    return [browser.ENV_AUTOFIX, results, asdict(browser.InstallResult(-1, "fixture"))]


async def observe(mode, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if mode == "native":
        sys.path.insert(0, str(root))
    else:
        sys.path.insert(0, str(worker))
        from sayu_compat import install

        install("Fixture", "", root / "data")
    from gsuid_core import security_manager as api
    from gsuid_core.utils.api.ambr import utils as ambr

    report = {
        "browser": await browser_settings(),
        "addresses": addresses(api),
        "counters": counters(api),
        "tables": tables(ambr),
    }
    if mode == "loader":
        from gsuid_core.config import core_config
        from port_errors import Unsupported

        try:
            core_config.get_config("TRUSTED_IPS")
        except Unsupported:
            pass
        else:
            raise AssertionError("host address policy became available")
        ambr.PROP_MAP.clear()
        install("AnotherFixture", "", root / "next")
        from gsuid_core import security_manager as fresh
        from gsuid_core.utils.api.ambr import utils as fresh_ambr

        assert api is not fresh and not fresh.sec_manager.status
        assert fresh.auth_rate_limiter.record_failure("192.0.2.15") == 4
        assert tables(fresh_ambr) == report["tables"]
        try:
            api.trusted_proxy_ips()
        except Unsupported:
            pass
        else:
            raise AssertionError("retired address defaults were still readable")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--mode", choices=("native", "loader"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    worker = args.worker.resolve()
    if sha256(worker.read_bytes()).hexdigest() != args.sha256:
        parser.error("worker hash mismatch")
    if args.mode:
        report = asyncio.run(observe(args.mode, worker))
    else:
        report = {"reference": COMMIT, "worker_sha256": args.sha256}
        with tempfile.TemporaryDirectory(prefix="sayu-local-api-") as temp:
            for mode in ("native", "loader"):
                work = Path(temp) / mode
                work.mkdir()
                if mode == "native":
                    report.update(copy_reference(args.reference, work))
                output = work / "result.json"
                subprocess.run(
                    [
                        sys.executable
                        if mode == "native"
                        else str(args.loader_python.resolve()),
                        "-IB",
                        "-X",
                        "utf8",
                        str(Path(__file__).resolve()),
                        "--mode",
                        mode,
                        "--worker",
                        str(worker),
                        "--sha256",
                        args.sha256,
                        "--output",
                        str(output),
                    ],
                    cwd=work,
                    check=True,
                    timeout=60,
                )
                report[mode] = json.loads(output.read_bytes())
        assert report["native"] == report["loader"]
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
