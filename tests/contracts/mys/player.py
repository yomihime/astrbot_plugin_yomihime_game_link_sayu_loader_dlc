"""Inputs and evidence shared by publisher account and role scenarios."""

import asyncio
import json
import runpy
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from functools import partial
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from contracts.delivery.player_delivery_contract import ROOT, add_core_archive_options, add_paired_options, check
from contracts.support.host_fixture import owner_database


def digest(value):
    return sha256(value.encode("utf8")).hexdigest()


def ascii_digest(value):
    return sha256(value.encode("ascii")).hexdigest()


def actor_database(profile, actor="alice"):
    """Resolve a single synthetic actor using the identities actually sent to the worker."""
    identities = sys.modules["sayu_player_fixture_state"].identities
    identity, = [value for key, value in identities.items() if key.endswith(":" + actor)]
    return owner_database(profile, identity)


def saved_roles(profile, actor, game):
    db, owner, adapter = actor_database(profile, actor)
    if not db.exists():
        return owner, adapter, []
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='gsuser'").fetchone():
            return owner, adapter, []
        role = {"genshin": "uid", "starrail": "sr_uid"}[game]
        rows = conn.execute(
            f"SELECT user_id,bot_id,{role},mys_id,cookie,stoken FROM gsuser"
        ).fetchall()
    return owner, adapter, rows


def native_text(row, command, handler, requests):
    """Match the complete upstream request trace before using its reply as the oracle."""
    assert row["input"] == command and row["adapter"] == "test-platform-1", row["case"]
    assert not row["external_http"] and row["executed_handlers"] == [handler], row["case"]
    assert row["http_details"] == requests, row["case"]
    (part,) = row["parts"]
    return part["text"]


def check_role_read(row, case, sequence):
    if sequence is None:
        assert not row["http_details"]
        return
    (request,) = row["http_details"]
    assert request["checked_application"] and request["sequence"] == sequence
    assert request["path"] == case.role_path and request["query"] == case.query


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


SEED = ROOT / "tests/player_fixture/cn_note_seed.py"
EXCHANGE = ROOT / "tests/player_fixture/exchange_arguments.py"


def install_probe(source, folder, *, role_ids=False):
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, folder / "__init__.py")
    if role_ids:
        shutil.copyfile(Path(__file__).with_name("fixture_role_ids.py"), folder / "fixture_role_ids.py")
    return folder.parent


def native_probe(scenarios, handlers, *, plugin=SEED, isolated=True, child_args=()):
    """Install only this operation's transport and handlers in the native process."""
    from contracts.accounts import upstream_account_contract
    from contracts.mys import mys_package_session_fixture as session

    def collect(key, stored):
        runpy.run_path(str(plugin))
        session.reply, commands = scenarios(key, stored)
        return commands

    trace = partial(session.handler_trace, extra=handlers)
    options = dict(inherit_path=False, primary_adapter="test-platform-1") if isolated else {}
    with patch.multiple(session, scenarios=collect, handler_trace=trace, reply=session.reply):
        upstream_account_contract.run_upstream(child_args=child_args, **options)


async def restart(enable):
    await enable(False)
    await enable(True)
