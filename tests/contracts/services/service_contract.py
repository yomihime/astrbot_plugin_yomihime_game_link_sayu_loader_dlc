"""Compare registered routes, activation and persistence over two isolated processes."""

import argparse
import asyncio
from contextlib import nullcontext
import hashlib
import importlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

FIXTURE = ROOT / "tests/service_fixture/service_probe"
NAME = FIXTURE.name


async def probe(mode, phase, work):
    from contracts.support.native_contract import offline

    sys.addaudithook(offline)
    if mode == "native":
        sys.path.insert(0, str(work))
        from gsuid_core.utils.database.base_models import init_database

        await init_database()
        from gsuid_core.server import GsServer
        from gsuid_core.config import plugin_config_store

        manage = nullcontext
        server = GsServer()
        for declaration in server.load_plugin(work / "gsuid_core/plugins" / NAME):
            server.cached_import(*declaration)
    else:
        worker = work / "worker.pyz"
        sys.path.insert(0, str(worker))
        import sayu_compat as loader
        from service_settings import management_scope
        from functools import partial

        manage = partial(management_scope, writable=True)
        from plugin_runtime import PluginRuntime

        source = work / "plugins"
        loader.install(
            NAME, "sp", work / "data", source_root=source, runtime_mode="package"
        )
        PluginRuntime(work / "data").import_package(source, NAME)

    plugin = importlib.import_module(f"plugins.{NAME}")
    from gsuid_core.handler import _check_command, _extract_meta_segment, _sv_authorized
    from gsuid_core.models import Event, Message, MessageReceive

    async def handler_checks():
        meta = Message("meta-poke", {"user_id": "actor"})
        frame = MessageReceive(content=[Message("text", "body")])
        assert _extract_meta_segment(frame) is None
        frame.content.extend([meta, Message("meta-other")])
        assert _extract_meta_segment(frame) is meta

        service, owner = plugin.moderated, plugin.plugin
        event = Event(
            raw_text="spact",
            bot_self_id="receiver",
            user_type="group",
            user_id="actor",
            group_id="room",
            user_pm=2,
            is_tome=True,
        )
        trigger = service.TL["fullmatch"]["spact"]
        matches = {}
        await _check_command(trigger, 8, Event(raw_text="other"), matches)
        assert not matches
        await _check_command(trigger, 4, event, matches)
        assert matches == {trigger: 4}
        assert not _sv_authorized(service, event, 6)

        observed = []
        for acl, item in (
            (service.black_list, "actor"),
            (owner.black_list, "room"),
            (owner.white_list, "elsewhere"),
            (owner.white_list, ""),
            (owner.bot_white_list, "other"),
            (owner.bot_white_list, "receiver"),
            (owner.bot_black_list, "receiver"),
            (owner.bot_black_list, ""),
        ):
            acl.append(item)
            try:
                allowed = _sv_authorized(service, event, 2)
                if mode == "loader":
                    try:
                        reply = await loader.dispatch_event(event, mapped=True)
                    except loader.NoMatch:
                        assert not allowed
                    else:
                        assert allowed and reply == [{"text": "granted"}]
                observed.append(allowed)
            finally:
                acl.pop()
        expected = [False, False, False, True, False, True, False, True]
        assert observed == (expected if owner.enabled else [False] * len(expected))
        return observed

    async def snapshot():
        from gsuid_core.sv import config_plugins

        config = config_plugins[NAME]
        moderated = config["sv"][plugin.moderated.name]
        declaration = [
            config["name"],
            config.get("pm"),
            config["area"],
            moderated.get("pm"),
            moderated["area"],
        ]
        assert declaration == [NAME, 6, "SV", 2, "GROUP"]
        allowed = []
        registered = []
        for sv, text in [
            (plugin.query, "spquery"),
            (plugin.restricted, "sprestricted"),
        ]:
            if mode == "native":
                ev = SimpleNamespace(
                    raw_text=text,
                    is_tome=False,
                    group_id="room",
                    user_id="actor",
                    user_type="group",
                    bot_self_id="adapter",
                )
                routes = list(sv.TL["fullmatch"].values())
                registered.append(len(routes))
                allowed.append(
                    _sv_authorized(sv, ev, 6)
                    and any(route.check_command(ev) for route in routes)
                )
            else:
                routes = [
                    r for r in loader.registered_triggers() if r["service"] == sv.name
                ]
                registered.append(len(routes))
                try:
                    await loader.dispatch(
                        text,
                        actor_id="actor",
                        group_id="room",
                        conversation_kind="group",
                    )
                except loader.NoMatch:
                    allowed.append(False)
                else:
                    allowed.append(True)
        identity_matrix = []
        for pm, user, group, area, addressed in [
            (2, "actor", "room", "group", True),
            (6, "actor", "room", "group", True),
            (0, "excluded", "room", "group", True),
            (0, "actor", "elsewhere", "group", True),
            (0, "actor", "room", "direct", True),
            (0, "actor", "room", "group", False),
        ]:
            ev = Event(
                raw_text="spact",
                user_pm=pm,
                user_id=user,
                group_id=group,
                user_type=area,
                is_tome=addressed,
            )
            if mode == "native":
                accepted = _sv_authorized(plugin.moderated, ev, pm) and any(
                    trigger.check_command(ev)
                    for trigger in plugin.moderated.TL["fullmatch"].values()
                )
            else:
                try:
                    reply = await loader.dispatch_event(ev, mapped=True)
                except loader.NoMatch:
                    accepted = False
                else:
                    accepted = reply == [{"text": "granted"}]
            identity_matrix.append(accepted)
        return {
            "declaration": declaration,
            "live_acl": await handler_checks(),
            "identity_matrix": identity_matrix,
            "registered": registered,
            "allowed": allowed,
            "priority": plugin.query.priority,
            "plugin_enabled": plugin.plugin.enabled,
            "service_enabled": plugin.query.enabled,
        }

    result = [await snapshot()]
    if phase == 1:
        with manage():
            plugin.activate()
        result.append(await snapshot())
        with manage():
            plugin.close_plugin()
        result.append(await snapshot())
    else:
        with manage():
            plugin.close_service()
        result.append(await snapshot())
    with manage():
        from gsuid_core.config import plugin_config_store

        plugin_config_store.save_dirty()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--mode", choices=["native", "loader"], help=argparse.SUPPRESS)
    parser.add_argument("--phase", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.mode:
        report = asyncio.run(probe(args.mode, args.phase, Path.cwd()))
    else:
        from contracts.support.reference import copy_reference, COMMIT, REFERENCE

        if args.worker:
            worker = args.worker.read_bytes()
        else:
            from build_local import worker_archive

            worker = worker_archive({"package": NAME, "prefix": "sp"})

        report = {
            "reference": COMMIT,
            "worker_sha256": hashlib.sha256(worker).hexdigest(),
            "fixture_sha256": hashlib.sha256(
                (FIXTURE / "__init__.py").read_bytes()
            ).hexdigest(),
        }
        with tempfile.TemporaryDirectory(prefix="sayu-service-probe-") as tmp:
            for mode in ("native", "loader"):
                work = Path(tmp) / mode
                work.mkdir()
                source = work / "plugins"
                if mode == "native":
                    report["manifest"] = copy_reference((args.reference or REFERENCE).resolve(), work)
                    source = work / "gsuid_core/plugins"
                else:
                    (work / "worker.pyz").write_bytes(worker)
                shutil.copytree(FIXTURE, source / NAME)
                phases = []
                for phase in (1, 2):
                    path = work / f"phase-{phase}.json"
                    subprocess.run(
                        [
                            sys.executable,
                            "-I",
                            "-B",
                            "-X",
                            "utf8",
                            __file__,
                            "--output",
                            str(path),
                            "--mode",
                            mode,
                            "--phase",
                            str(phase),
                        ],
                        cwd=work,
                        check=True,
                        timeout=60,
                    )
                    phases.append(json.loads(path.read_bytes()))
                report[mode] = phases
        assert report["native"] == report["loader"], report
        stages = [row for phase in report["loader"] for row in phase]
        assert all(
            row["registered"] == [1, 1] and not row["allowed"][1] for row in stages
        )
        assert [row["allowed"][0] for row in stages] == [
            False,
            True,
            False,
            False,
            False,
        ]
        assert [row["priority"] for row in stages] == [5, 2, 2, 2, 3]
        assert stages[2] == stages[3]
        assert all(
            row["identity_matrix"]
            == [row["plugin_enabled"], False, False, False, False, False]
            for row in stages
        )
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
