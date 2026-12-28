"""Lazy contract selection. A process owns one case, never an entire suite."""

import argparse
import json
import subprocess
import sys
from contextvars import ContextVar
from hashlib import sha256
from importlib import import_module
from pathlib import Path

from contracts import paired

# Do not discover tests by importing them. Native and packaged cases deliberately
# need different dependencies and some verify that optional modules stay absent.
_SCENARIOS = {
    "accounts": (
        "account_enumeration account_intake account_refresh binding binding_snapshot "
        "binding_upsert genshin_compute genshin_role_records owner_poster owner_records "
        "owner_role_policy owner_schema player_json player_read profile_store "
        "role_form_http sign starrail_profile starrail_roster stored_user upstream_account"
    ).split(),
    "ai": "ai command discovery identity journal outbound planning retrieval store timeline".split(),
    "config": "adapter_log config config_manager core_config_log trace_metadata user_language".split(),
    "delivery": "catalog_delivery player_delivery public_stats published_dataset_images".split(),
    "integration": "check_local core_command loader paired_dispatch".split(),
    "inventory": "audit_package_init contract_inventory".split(),
    "media": "help image_io image_tools layout long_image media_local published_media".split(),
    "messaging": (
        "bot_identity command_dialogue command_reply inbound_adapter message notification "
        "reply_spacing subscribe sv_routing target trigger trigger_dispatch upload"
    ).split(),
    "mys": (
        "account activity api_surface bbs cache cn_note daily_card device device_binding "
        "domestic_enrollment empty_roles exchange_arguments exchange_regions fixed_get "
        "game_cookie game_session history initial_fingerprint ledger live_exchange models "
        "multi_exchange passport read_error reference request_types role_card "
        "role_card_loader role_cookie"
    ).split(),
    "plugins": (
        "author management management_web native_package package_discovery plugin_local "
        "plugin_surface profile_loading"
    ).split(),
    "runtime": (
        "app_life approval core_directory lifecycle_registration pool record_tasks "
        "scheduler scheduler_timing shutdown_event startup_order vault worker_restart"
    ).split(),
    "services": (
        "anonymous_ipc gss hakush minigg minigg_catalog mirror_speed public_api "
        "resource_download resource_startup service service_read traffic"
    ).split(),
    "storage": (
        "backup_files cache cache_maintenance data_path database_bind database_engine "
        "history_cache orm orm_lifecycle orm_plugin orm_retention push_model "
        "sqlite_transaction table_management"
    ).split(),
    "support": "native".split(),
    "waves": (
        "account_lookup binding_cleanup binding_quota credential_renewal "
        "owner_rows owner_preference refresh_dispatch role_list role_record "
        "stamina_expiry stamina_handler"
    ).split(),
}

_DIRECTORY = Path(__file__).resolve().parent
_CURRENT = ContextVar("contract_command")
_TOOLS = {"audit_package_init", "contract_inventory", "check_local"}


def _catalog():
    cases = {}
    for group, names in _SCENARIOS.items():
        for name in names:
            prefix = group + "_" if group in ("ai", "mys", "waves") and name != group else ""
            suffix = "" if name in _TOOLS else "_contract"
            cases[group, name] = f"contracts.{group}.{prefix}{name}{suffix}"
    return cases


SCENARIOS = _catalog()
PAIRS = {(group, key.removeprefix("ai_")): key for key, group in paired.CASES.items()}
IPC = ("mys", "_enrollment")
# The framed stdin peer is private to its parent and is never advertised in list.
SCENARIOS[IPC] = "contracts.mys.mys_native_enrollment"


def case_command(group, case, *, directory=_DIRECTORY):
    """Absolute Python arguments for re-entry from any working directory."""
    if (group, case) not in SCENARIOS:
        raise KeyError((group, case))
    return "-IB", "-X", "utf8", str(directory.resolve()), group, case


def current_command():
    """Repeat the active scenario when a shared driver starts another interpreter."""
    return _CURRENT.get()


def observe_child(python, *arguments, output, cwd, timeout, env=None):
    """Run a phase of the selected case, then read its report only on success."""
    subprocess.run(
        [python, *current_command(), *arguments, "--output", output],
        cwd=cwd, env=env, timeout=timeout, check=True,
    )
    return json.loads(output.read_bytes())


class CaseParser(argparse.ArgumentParser):
    def paths(self, *names, required=True):
        for name in names:
            self.add_argument("--" + name, type=Path, required=required)

    def worker(self):
        self.paths("worker")
        self.add_argument("--worker-sha256", required=True)

    def verified_worker(self, args):
        """Validate the actual bytes before importing the packaged test subject."""
        archive = args.worker.resolve()
        if sha256(archive.read_bytes()).hexdigest() != args.worker_sha256:
            self.error("worker hash mismatch")
        return archive

    def loader_python(self):
        self.add_argument("--loader-python", type=Path, default=Path(sys.executable))


def run(group, case, options):
    if (group, case) in PAIRS:
        parser = CaseParser(prog=f"{sys.argv[0]} {group} {case}", description=paired.__doc__)
        parser.set_defaults(case=PAIRS[group, case])
        paired.add_arguments(parser)
        return paired.run_pair(parser, parser.parse_args(options))
    tail = case_command(group, case)
    previous = sys.argv
    token = _CURRENT.set(tail)
    try:
        # Some upstream fixtures forward their original arguments to the next
        # generation. Keep suite selectors out of that payload, including on errors.
        sys.argv = [f"{previous[0]} {group} {case}", *options]
        module = import_module(SCENARIOS[group, case])
        module.run_case(CaseParser(description=module.__doc__))
    finally:
        sys.argv = previous
        _CURRENT.reset(token)


def selections(group):
    return sorted(
        name for scope, name in SCENARIOS.keys() | PAIRS.keys()
        if scope == group and (scope, name) != IPC
    )


def main():
    if not __debug__:
        raise RuntimeError("Contracts require enabled assertions")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", choices=["list", *_SCENARIOS], help="List cases or choose a suite")
    parser.add_argument("case", nargs="?")
    parser.add_argument("options", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.group == "list":
        if args.options or (args.case and args.case not in _SCENARIOS):
            parser.error("expected list [group]")
        if args.case is None:
            for group in _SCENARIOS:
                print(group, len(selections(group)), sep="\t")
        else:
            for name in selections(args.case):
                key = PAIRS.get((args.case, name))
                print(args.case, name, *(paired.requirements(key) if key else ()), sep="\t")
        return
    if (args.group, args.case) != IPC and args.case not in selections(args.group):
        parser.error("select a case from " + ", ".join(selections(args.group)))
    run(args.group, args.case, args.options)
