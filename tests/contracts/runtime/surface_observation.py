"""Run the declaration inventory's read-only attribute probe in a disposable worker."""

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from zipfile import ZipFile

from build_local import ROOT, archive, worker_archive


def probe_archive(worker=None, expected_digest=None):
    if worker is None:
        return worker_archive({"package": "surface_probe", "prefix": "probe"}, offline=True)
    blob = worker.read_bytes()
    if hashlib.sha256(blob).hexdigest() != expected_digest:
        raise ValueError("frozen inventory worker digest mismatch")
    with ZipFile(io.BytesIO(blob)) as frozen:
        if len(set(frozen.namelist())) != len(frozen.namelist()):
            raise ValueError("ambiguous worker member")
        members = {name: frozen.read(name) for name in frozen.namelist()}
    # The self-owned fixture runs in its own empty directory with no network or
    # owner capabilities. Keep every executable module from the measured build.
    members["game_profile.py"] += (
        b"\nPACKAGE = 'surface_probe'\nPREFIX = 'probe'\nMODULE_ROUTE = ''\n"
        b"RUNTIME_MODE = 'package'\nOFFLINE = True\nPUBLIC_RESOURCES_ONLY = False\nOWNER_WRITES = ()\n"
    )
    return archive(members)


def observe(declarations, interpreter, *, worker=None, expected_digest=None, explicit_imports=()):
    plugin = "surface_probe"
    payload = probe_archive(worker, expected_digest)
    with tempfile.TemporaryDirectory(prefix="sayu-surface-") as tmp:
        work = Path(tmp)
        source = work / "source"
        target = source / plugin
        target.mkdir(parents=True)
        shutil.copyfile(
            ROOT / "tests/surface_fixture" / plugin / "__init__.py",
            target / "__init__.py",
        )
        (target / "declarations.json").write_text(
            json.dumps({"modules": declarations, "imports": sorted(explicit_imports)}), encoding="utf8"
        )
        worker = work / "worker.pyz"
        worker.write_bytes(payload)
        data = work / "data"
        env = {
            key: val
            for key, val in os.environ.items()
            if key.upper() in {"SYSTEMROOT", "WINDIR", "LANG"}
        }
        env.update(TMP=tmp, TEMP=tmp, TMPDIR=tmp)
        result = subprocess.run(
            [
                str(interpreter.resolve()),
                "-IB",
                "-X",
                "utf8",
                str(worker),
                str(source),
                str(data),
            ],
            cwd=work,
            env=env,
            input=b"",
            stdout=subprocess.PIPE,
            check=True,
            timeout=120,
        )
        frame = result.stdout
        if len(frame) < 4 or int.from_bytes(frame[:4], "big") != len(frame) - 4:
            raise ValueError("incomplete surface probe response")
        ready = json.loads(frame[4:])
        if not ready.get("ready") or ready.get("failed_modules") != 0:
            raise ValueError("surface probe failed to load")
        (output,) = data.rglob("observations.json")
        observations = json.loads(output.read_bytes())
        if observations.keys() != declarations.keys():
            raise ValueError("surface probe returned a different module inventory")
    return hashlib.sha256(payload).hexdigest(), observations
