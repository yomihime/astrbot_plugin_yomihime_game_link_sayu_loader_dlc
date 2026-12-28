"""Inputs and evidence shared by publisher account and role scenarios."""

import asyncio
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile

from contracts.delivery.player_delivery_contract import ROOT, add_core_archive_options, add_paired_options, check


def player_options(parser, *, profiles=("genshin", "starrail"), current=False):
    """Keep legacy and current reference selection explicit for each operation."""
    if current:
        add_paired_options(parser, require_commit=True)
    else:
        add_core_archive_options(parser)
        parser.add_argument("--core-commit", required=True)
    parser.paths("core", "package", "native", "output")
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=profiles, required=True)


def write_result(args, report, native, *, reference=None):
    report.update(native_sha256=sha256(native).hexdigest(), core=args.core_commit,
                  core_archive=args.core_archive_sha256)
    if reference is not None:
        report["reference"] = reference
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


def compare_player(
    parser, native, prepare, *, profiles=("genshin", "starrail"), current=False,
    reference=None, directory=ROOT / ".sayu-local",
):
    """Collect a native baseline or replay it through an isolated Core deployment."""
    if any(arg == "--mode" or arg.startswith("--mode=") for arg in sys.argv[1:]):
        return native()
    player_options(parser, profiles=profiles, current=current)
    args = parser.parse_args()
    raw = args.native.read_bytes()
    with tempfile.TemporaryDirectory(dir=directory) as folder:
        work = Path(folder)
        case, args.source = prepare(args, raw, work)
        report = asyncio.run(check(args, work, case))
    write_result(args, report, raw, reference=reference)
