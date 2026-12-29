"""Create reproducible archives directly from the pinned Git objects."""

import hashlib
import subprocess
import zipfile
from pathlib import PureWindowsPath

from sayu_build.artifacts import pending_file

try:
    from ntpath import isreserved
except ImportError:  # Python 3.12

    def isreserved(name):
        return PureWindowsPath(name).is_reserved()


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def repository_path(directory, spec):
    # Reuse a developer's checkout without reading or changing its working tree.
    checkout = directory / spec["directory"]
    if (checkout / ".git").exists():
        return checkout
    return directory / "upstream.git"


def git(repo, *args):
    return ["git", "--no-replace-objects", "-C", str(repo), *args]


def fetch(repository, spec):
    url = f"https://github.com/{spec['repository']}.git"
    commit = spec["commit"]
    if not repository.exists():
        subprocess.run(["git", "init", "--bare", str(repository)], check=True)
    have_commit = subprocess.run(
        git(repository, "--no-lazy-fetch", "cat-file", "-e", commit + "^{commit}"),
        stderr=subprocess.DEVNULL,
    )
    if have_commit.returncode:
        subprocess.run(
            git(repository, "fetch", "--no-tags", "--depth=1", url, commit), check=True
        )
    # Plugins can load resources and configuration relative to the repository root.
    objects = subprocess.check_output(
        git(
            repository,
            "rev-list",
            "--objects",
            "--missing=print",
            "--no-walk",
            commit,
        )
    )
    missing = [row[1:] for row in objects.splitlines() if row.startswith(b"?")]
    if missing:
        fetched = subprocess.run(
            git(
                repository,
                "fetch",
                "--no-tags",
                "--no-write-fetch-head",
                "--stdin",
                url,
            ),
            input=b"\n".join(missing) + b"\n",
        )
        if fetched.returncode:
            # Some remotes allow fetching a published commit but not individual
            # unadvertised blob IDs. Hydrate its full tree without changing refs.
            subprocess.run(
                git(
                    repository,
                    "fetch",
                    "--no-tags",
                    "--no-write-fetch-head",
                    "--refetch",
                    "--no-filter",
                    "--depth=1",
                    url,
                    commit,
                ),
                check=True,
            )


def zip_entry(name):
    entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
    entry.create_system = 3
    entry.external_attr = 0o100644 << 16
    return entry


def safe_name(name):
    parts = name.split("/")
    return all(
        part
        and part not in (".", "..")
        and not part.endswith((" ", "."))
        and not any(char in '<>:"\\|?*' or ord(char) < 32 for char in part)
        and not isreserved(part)
        for part in parts
    )


def snapshot_source(spec):
    package = spec["package"]
    if not safe_name(package) or "/" in package:
        raise ValueError("unsafe snapshot package name")
    source_file = spec.get("source_file")
    if source_file is not None and (
        not isinstance(source_file, str)
        or not safe_name(source_file)
        or not source_file.endswith(".py")
    ):
        raise ValueError("invalid single-file plugin path")
    return package, source_file


def write_snapshot(repository, spec, output):
    package, source_file = snapshot_source(spec)
    tree = subprocess.check_output(
        git(
            repository,
            "--no-lazy-fetch",
            "--literal-pathspecs",
            "ls-tree",
            "-r",
            "-z",
            spec["commit"],
            *(["--", source_file] if source_file is not None else []),
        )
    )
    names = set()
    # Read raw blobs. Git archives and working trees can apply end-of-line or
    # attribute conversions, changing the Python sources and snapshot digest.
    with (
        subprocess.Popen(
            git(repository, "--no-lazy-fetch", "cat-file", "--batch"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        ) as process,
        zipfile.ZipFile(output, "w") as dest,
    ):
        try:
            for record in tree.split(b"\0"):
                if not record:
                    continue
                header, raw_name = record.split(b"\t", 1)
                mode, kind, oid = header.split()
                name = raw_name.decode("utf-8")
                if source_file is not None and name != source_file:
                    raise ValueError("single-file plugin must name a tracked file")
                if kind != b"blob" or mode not in (b"100644", b"100755"):
                    raise ValueError(f"Unsupported Git object: {name!r}")
                if not safe_name(name):
                    raise ValueError(f"Unsafe snapshot entry: {name!r}")
                if name.casefold() in names:
                    raise ValueError(f"Duplicate snapshot entry: {name!r}")
                names.add(name.casefold())
                process.stdin.write(oid + b"\n")
                process.stdin.flush()
                result = process.stdout.readline().split()
                if len(result) != 3 or result[:2] != [oid, b"blob"]:
                    raise ValueError(f"Missing Git blob for {name!r}; run prepare.py")
                size = int(result[2])
                raw = process.stdout.read(size)
                if len(raw) != size or process.stdout.read(1) != b"\n":
                    raise RuntimeError(f"Incomplete Git blob for {name!r}")
                member = f"{package}.py" if source_file is not None else f"{package}/{name}"
                dest.writestr(zip_entry(member), raw)
        finally:
            process.stdin.close()
        if process.wait():
            raise RuntimeError(f"Failed to read pinned Git objects for {package}")
    if not names:
        raise ValueError(f"Empty plugin tree for {package}")


def check_package(package):
    name = package.removesuffix("-dev")
    if not name.isidentifier() or name.startswith("_") or not safe_name(package):
        raise ValueError("expected a Python package name or a single .py file")


def snapshot_directory(source, package, runtime):
    """Freeze a trusted, unpacked plugin explicitly selected in AstrBot."""
    check_package(package)
    names = set()
    with pending_file(runtime) as pending:
        with zipfile.ZipFile(pending, "w") as archive:
            for folder, dirs, files in source.walk(on_error=_raise_walk_error):
                dirs[:] = sorted(d for d in dirs if d not in {".git", ".venv", "__pycache__"})
                for name in sorted(dirs + files):
                    path = folder / name
                    if not safe_name(name) or path.resolve(strict=True) != path:
                        raise ValueError("invalid local plugin path")
                for name in sorted(files):
                    path = folder / name
                    if name.endswith((".pyc", ".pyo")):
                        continue
                    rel = path.relative_to(source).as_posix()
                    if not path.is_file() or rel.casefold() in names:
                        raise ValueError("invalid local plugin member")
                    names.add(rel.casefold())
                    archive.writestr(zip_entry(f"{package}/{rel}"), path.read_bytes())
        if not any(name.endswith(".py") for name in names):
            raise ValueError("empty plugin tree")
        return _publish_snapshot(pending, package, runtime)


def _raise_walk_error(error):
    raise error


def _publish_snapshot(pending, package, runtime):
    sha = file_digest(pending)
    target = runtime / f"{package}-{sha}.zip"
    if not target.exists() or file_digest(target) != sha:
        pending.replace(target)
    return sha


def snapshot_local(source, package, runtime):
    """Freeze a standalone file or the exact committed tree, never the working tree."""
    check_package(package)
    with pending_file(runtime) as pending:
        if source.is_file() and source.suffix == ".py":
            with zipfile.ZipFile(pending, "w") as out:
                out.writestr(zip_entry(package + ".py"), source.read_bytes())
        elif source.is_dir() and (source / ".git").exists():
            commit = subprocess.check_output(
                git(source, "rev-parse", "--verify", "HEAD^{commit}"), text=True
            ).strip()
            write_snapshot(source, {"package": package, "commit": commit}, pending)
        else:
            raise ValueError("expected a .py file or the root of a local Git checkout")
        return _publish_snapshot(pending, package, runtime)


def pinned_snapshot(directory, spec, runtime):
    package, source_file = snapshot_source(spec)
    expected = spec["snapshot_sha256"]
    target = runtime / f"{package}-{expected}.zip"
    if target.exists() and file_digest(target) == expected:
        with zipfile.ZipFile(target) as cached:
            members = cached.namelist()
            if source_file is not None and members != [package + ".py"]:
                raise ValueError("pinned archive differs from the single-file layout")
            if source_file is None and (not members or not all(name.startswith(package + "/") for name in members)):
                raise ValueError("pinned archive differs from the package directory layout")
        return target
    with pending_file(runtime) as pending:
        write_snapshot(repository_path(directory, spec), spec, pending)
        if file_digest(pending) != expected:
            raise ValueError(f"Source snapshot digest differs for {spec['package']}")
        pending.replace(target)
    return target
