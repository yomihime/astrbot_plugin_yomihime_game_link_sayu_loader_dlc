"""Prepare a complete pinned upstream package and its project-private interpreter."""

import argparse
from pathlib import Path

from sayu_build import ROOT
from sayu_build.environments import prepare_environment
from sayu_build.plugin_profiles import DEFAULT_REQUIREMENTS, prepare_plugin, sample_locks
from sayu_build.reference import prepare_reference
from sayu_build.snapshot import fetch, pinned_snapshot, repository_path


def main():
    locks = sample_locks()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=locks, nargs="?")
    parser.add_argument(
        "--fetch-reference", action="store_true",
        help="fetch the pinned GsCore build inputs once without installing GsCore",
    )
    parser.add_argument(
        "--plugin", type=Path, help="local Git checkout or standalone Python file"
    )
    parser.add_argument("--route", help="YGL route for the local plugin")
    parser.add_argument("--package", help="override the upstream import name")
    parser.add_argument(
        "--requirements", type=Path, help="complete pinned worker dependency lock"
    )
    parser.add_argument(
        "--public", action="store_true", help="also allow public queries"
    )
    parser.add_argument(
        "--account", action="store_true",
        help="allow the account command to access this plugin's private owner records",
    )
    args = parser.parse_args()
    if args.plugin:
        if args.profile or not args.route:
            parser.error("--plugin requires --route and cannot select a sample")
    elif (
        not args.profile
        or args.route
        or args.package
        or args.requirements
        or args.public
        or args.account
    ):
        parser.error("select a sample or provide --plugin and --route")
    if args.fetch_reference:
        prepare_reference()
    if args.plugin:
        print(
            prepare_plugin(
                ROOT / ".sayu-local",
                args.plugin,
                args.route,
                requirements=args.requirements or DEFAULT_REQUIREMENTS,
                package=args.package,
                public=args.public,
                account=args.account,
            )
        )
        return
    key = args.profile
    spec = locks[key]
    directory = ROOT / ".sayu-local" / key
    directory.mkdir(parents=True, exist_ok=True)
    fetch(repository_path(directory, spec), spec)
    pinned_snapshot(directory, spec, directory.parent / "runtime")
    print(prepare_environment(directory, ROOT / "profiles" / f"{key}-requirements.txt"))


if __name__ == "__main__":
    main()
