"""Run the declaration inventory's read-only attribute probe in a disposable worker."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from build_local import ROOT, worker_archive


def observe(declarations, interpreter):
    plugin = "surface_probe"
    archive = worker_archive({"package": plugin, "prefix": "probe"}, offline=True)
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
            json.dumps(declarations), encoding="utf8"
        )
        worker = work / "worker.pyz"
        worker.write_bytes(archive)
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
    return hashlib.sha256(archive).hexdigest(), observations
