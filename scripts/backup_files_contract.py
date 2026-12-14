"""Compare daily backup retention and cache cleanup in two private resource roots."""

import argparse
import asyncio
from datetime import date, timedelta
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from current_reference import COMMIT, REFERENCE, copy_reference  # noqa: E402
from native_contract import offline  # noqa: E402


def cleanup(clear, root):
    root.mkdir(parents=True)
    (root / "nested.jpg").mkdir()
    for file in ("a.jpg", "b.png", "nested.jpg/c.jpg"):
        (root / file).write_text("fixture", "ascii")

    def inventory():
        return sorted(x.relative_to(root).as_posix() for x in root.rglob("*"))

    clear(root, "*.jpg")
    first = inventory()
    clear(root, "**/*.jpg")
    second = inventory()
    clear(root / "missing", "*.jpg")
    return [first, second]


async def exercise(worker):
    sys.addaudithook(offline)
    here = Path.cwd()
    if worker:
        sys.path.insert(0, str(worker))
        import sayu_compat
        from plugin_runtime import PluginRuntime
        from port_errors import Unsupported

        data = here / "data"
        source = here / "source"
        plugin = source / "Example"
        plugin.mkdir(parents=True)
        (plugin / "__init__.py").touch()
        sayu_compat.install("Example", "eg", data, source_root=source)
        runtime = PluginRuntime(data)
        runtime.install(source, "Example")
    else:
        sys.path.insert(0, str(here))

    from gsuid_core.data_store import get_res_path
    from gsuid_core.utils.backup.backup_files import backup_file, clear_path_all_file

    root = get_res_path("Example")
    directory = root / "copies"
    directory.mkdir(parents=True)
    source = root / "test.multi.txt"
    today = date.today()

    def dated(days):
        day = today - timedelta(days=days)
        return directory / f"test.multi_BAK_{day:%Y_%d_%b}.txt"

    for days in (2, 5, 6):
        dated(days).write_bytes(b"old")
    source.write_bytes(b"first")
    assert await backup_file(source, directory) is None
    assert dated(0).read_bytes() == b"first" and not dated(5).exists()
    source.write_bytes(b"second")
    assert await backup_file(source, directory, 2) is None
    assert dated(0).read_bytes() == b"second" and not dated(2).exists()
    assert dated(6).read_bytes() == b"old"
    errors = []
    for src, dest in ((root / "missing", directory), (source, root / "missing")):
        try:
            await backup_file(src, dest)
        except FileNotFoundError as exc:
            errors.append(type(exc).__name__)
        else:
            raise AssertionError("missing path accepted")
    await backup_file(source, directory, 0)
    assert list(directory.iterdir()) == [dated(6)]
    files = cleanup(clear_path_all_file, root / "test")
    assert files == [["b.png", "nested.jpg", "nested.jpg/c.jpg"], ["b.png", "nested.jpg"]]
    if worker:
        async def denied(src, dest):
            try:
                await backup_file(src, dest)
            except Unsupported:
                return
            raise AssertionError("unexpected backup permission")

        for path, pattern in ((here, "*"), (root, "*"), (root / "test", "../*")):
            try:
                clear_path_all_file(path, pattern)
            except Unsupported:
                continue
            raise AssertionError("unexpected cleanup permission")
        await denied(plugin / "__init__.py", directory)
        await denied(source, here)
        await denied(source, directory / ".." / "copies")
        await denied(root / "credentials:stream", directory)
        await runtime.stop()
        await denied(source, directory)
    return dict(errors=errors, remaining=files, retained=dated(6).name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--worker-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--side", choices=("loader", "native"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    worker = args.worker.resolve()
    if sha256(worker.read_bytes()).hexdigest() != args.worker_sha256:
        parser.error("worker hash mismatch")
    if args.side:
        result = asyncio.run(exercise(worker if args.side == "loader" else None))
    else:
        result = dict(reference=COMMIT, worker_sha256=args.worker_sha256)
        with tempfile.TemporaryDirectory() as tmp:
            for side in ("native", "loader"):
                work = Path(tmp) / side
                work.mkdir()
                if side == "native":
                    copy_reference(args.reference, work)
                output = work / "result.json"
                subprocess.run([sys.executable, "-IB", "-X", "utf8", __file__, "--side", side,
                                "--worker", str(worker), "--worker-sha256", args.worker_sha256,
                                "--output", str(output)], cwd=work, timeout=120, check=True)
                result[side] = json.loads(output.read_bytes())
        assert result["native"] == result["loader"]
    args.output.write_text(json.dumps(result, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
