"""Compare the same plugin settings transaction in isolated native and Loader processes."""

import argparse
import asyncio
from contextlib import nullcontext
import datetime
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import get_args

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

def schema_cases():
    import msgspec
    from gsuid_core.data_store import get_res_path
    from gsuid_core.utils.plugins_config import models as s
    from gsuid_core.utils.plugins_config.gs_config import StringConfig, all_config_list

    p = get_res_path("probe/config") / "all.json"
    state = s.ButtonState()
    status = s.ButtonStatusField("ok", "Status")
    a = ("title", "description")
    leaf = {"label": s.GsStrConfig(*a, "start"), "div": s.GsDivider(*a)}
    inner = s.GsRepeatGroupConfig(*a, [], leaf)
    entries = [
        s.GsStrConfig(*a, "abc", regex="a.*", secret=True),
        s.GsBoolConfig(*a, False),
        s.GsDictConfig(*a, {"row": [7]}),
        s.GsListStrConfig(*a, ["x"]),
        s.GsListConfig(*a, [3]),
        s.GsIntConfig(*a, 4, options=[3, 4]),
        s.GsFloatConfig(*a, 6.5),
        s.GsImageConfig(*a, "image", "assets", "logo"),
        s.GsTimeRConfig(*a, (2, 3)),
        s.GsDivider(*a),
        s.GsFileUploadConfig(*a, "page", "assets", "page"),
        s.GsFilesUploadConfig(*a, "assets"),
        s.GsDateConfig(*a, datetime.date(2024, 2, 29)),
        s.GsTimeRangeConfig(*a, ((0, 15), (6, 25))),
        s.GsColorConfig(*a, "#ff0000"),
        s.GsButtonConfig(*a, state, "/api/test", "Run", status_fields=[status]),
        s.GsRepeatGroupConfig(*a, [], {"group": inner}),
        s.GsTimeConfig(*a, "legacy"),
    ]
    values = {type(item).__name__: item for item in entries}
    assert set(values) == {t.__name__ for t in get_args(s.GSC)}
    config = StringConfig("typed config", p, values)
    encoded = msgspec.json.encode(values)
    roundtrip = msgspec.json.decode(encoded, type=dict[str, s.GSC])
    assert config.get_raw_config() == msgspec.to_builtins(roundtrip)
    writes = [
        config.set_config("GsFloatConfig", 12),
        config.set_config("GsFloatConfig", True),
        config.set_config("GsDateConfig", "2024-02-30"),
        config.set_config("GsDateConfig", "2026-03-08"),
        config.set_config("GsTimeRConfig", [12, 18]),
        config.set_config("GsTimeRangeConfig", [[3, "04"], [5, 6]]),
        config.set_config("GsTimeRangeConfig", [[], None]),
        config.set_config("GsButtonConfig", "ignored"),
        config.set_button_state("GsIntConfig", state),
        config.set_button_state(
            "GsButtonConfig", s.ButtonState("done", 100, "ok", {"ok": "yes"})
        ),
        config.set_config(
            "GsRepeatGroupConfig",
            [None, {"group": [{"label": "child", "div": "ignored"}]}],
        ),
    ]
    untyped = config.get_raw_config()
    untyped["GsDateConfig"]["data"] = "not-a-date"
    untyped["broken"] = {"type": "external"}
    untyped["orphan"] = msgspec.to_builtins(s.GsStrConfig(*a, "keep"))
    p.write_text(json.dumps(untyped), encoding="utf8")
    values["GsIntConfig"].options = [4, 5]
    values["GsButtonConfig"].label = "Again"
    recovered = StringConfig("typed config", p, values)
    group = recovered["GsRepeatGroupConfig"].data
    assert group[0]["group"].data[0]["label"].data == "child"
    previous = StringConfig(
        "earlier",
        p.with_name("old.json"),
        {"GsStrConfig": s.GsStrConfig(*a, "old value")},
    )
    recovered.migrate_from(previous)
    assert (
        recovered["GsStrConfig"].data == "old value" and not previous.get_raw_config()
    )
    assert all_config_list["typed config"] is recovered
    return {
        "tagged_types": list(values),
        "wire_sha256": hashlib.sha256(encoded).hexdigest(),
        "writes": writes,
        "restored": recovered.get_raw_config(),
        "persisted_sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
        "state_view": s.button_state_view(recovered["GsButtonConfig"].data),
    }


def secret_mask_cases():
    from gsuid_core.utils.secret_mask import (
        is_secret_key_name, looks_masked, mask_mapping, mask_secret_value, unmask_against,
    )

    fields = {
        " Api-Key ": {"title": "sample", "data": ["abcdef", "abc", "", None]},
        "service_account_json": {"data": "sample"},
        "items": [{"secret": True, "data": "sample"}, {"label": "visible"}],
    }
    masked = mask_mapping(fields)
    assert is_secret_key_name(" Api-Key ") and not is_secret_key_name("items")
    assert masked[" Api-Key "]["data"] == ["ab****ef", "****", "", None]
    assert is_secret_key_name(" Service-Account-Json ")
    assert masked["service_account_json"]["data"] == "sa****le"
    assert masked["items"][0]["data"] == "sa****le"
    assert masked["items"][1] == fields["items"][1]
    assert mask_secret_value(7) == "****" and looks_masked(masked)
    masked[" Api-Key "]["data"][1:] = ["changed", "appended"]
    restored = unmask_against(masked, fields)
    assert restored[" Api-Key "]["data"] == ["abcdef", "changed", "appended"]
    assert restored["service_account_json"] == fields["service_account_json"]
    assert fields[" Api-Key "]["data"] == ["abcdef", "abc", "", None]
    assert unmask_against("****", None) == "****"
    return {"edited": restored, "retained": looks_masked(restored)}


def probe():
    from gsuid_core.data_store import get_res_path
    from gsuid_core.utils.plugins_config.gs_config import ConfigSetManager, StringConfig
    from gsuid_core.utils.plugins_config.models import (
        GsBoolConfig,
        GsIntConfig,
        GsStrConfig,
    )

    path = get_res_path("probe/config") / "values.json"
    defaults = {
        "flag": GsBoolConfig("Flag", "", False),
        "count": GsIntConfig("Number", "", 2),
        "name": GsStrConfig("Name", "", "A"),
    }
    config = StringConfig("probe", path, defaults)
    initial = config.get_raw_config()
    writes = [
        config.set_config("flag", True),
        config.set_config("count", True),
        config.set_config("name", "B"),
        config.set_config("absent", 5),
    ]
    moved = path.with_name("new.json")
    reopened = StringConfig("probe", [path, moved], defaults)
    manager = ConfigSetManager(get_res_path("probe/sets"), defaults)
    values = manager.get_config_dict("first")
    assert manager.get_config("first").set_config("count", 7)
    changed = manager.get_config_dict("first")
    assert changed["count"] == 7 and values["count"] == 2
    assert manager.get_config_dict("second") == values
    return {
        "sets": [values, changed],
        "initial": initial,
        "writes": writes,
        "same": reopened is config,
        "raw": reopened.get_raw_config(),
        "disk": json.loads(moved.read_bytes()),
        "migrated": not path.exists(),
        "default": reopened.get_config("absent").data,
        "keys": list(reopened),
        "length": len(reopened),
    }


def builtin_probe():
    from gsuid_core.data_store import CONFIGS_PATH, RES
    from gsuid_core.utils.plugins_config import gs_config

    # Compare every stored field (including UI metadata) under a shared
    # relative spelling for the two explicitly isolated data directories.
    def schema_digest(document):
        serialized = json.dumps(document, ensure_ascii=False, sort_keys=True)
        root = json.dumps(str(RES), ensure_ascii=False)[1:-1]
        return hashlib.sha256(serialized.replace(root, "<RES>").encode()).hexdigest()

    result = {}
    for name in (
        "core_plugins_config", "pic_upload_config", "send_pic_config", "log_config",
        "pic_gen_config", "sp_config", "database_config", "message_cache_config",
        "status_config", "pass_config", "bm_config", "backup_config",
    ):
        obj = getattr(gs_config, name)
        assert gs_config.all_config_list[obj.config_name] is obj
        assert obj.CONFIG_PATH.parent == CONFIGS_PATH
        values = obj.get_raw_config()
        on_disk = json.loads(obj.CONFIG_PATH.read_bytes())
        assert schema_digest(values) == schema_digest(on_disk), name
        result[name] = [obj.config_name, obj.plugin_name, list(values), schema_digest(values)]
    assert gs_config.sp_config["HelpMode"].data == "light"
    assert "HelpMode" not in gs_config.core_plugins_config.get_raw_config()
    assert not (RES / "core_config.json").exists()
    return result


async def button_probe():
    from gsuid_core.utils.plugins_config import button_action as api
    from gsuid_core.utils.plugins_config.gs_config import all_config_list

    owner = all_config_list["typed config"]
    endpoint = owner["GsButtonConfig"].endpoint
    entered, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def handler(report):
        calls.append(len(calls))
        if len(calls) == 2:
            raise ValueError("fixture error")
        report.update(phase="running", progress=-3, message="step", fields={"ok": "yes"})
        entered.set()
        await finish.wait()
        report.update(phase="success", progress=110, message="done")

    result = [await api.start_button(endpoint), await api.read_button("/api/missing")]
    assert all(row["status"] == 1 for row in result)
    for target, callback in (("invalid", handler), (endpoint, handler), (endpoint, handler),
                             (endpoint, lambda report: None)):
        try:
            api.register_config_button(target, callback)
        except ValueError as exc:
            result.append(str(exc))
    assert len(result) == 4
    result.append(await api.start_button(endpoint))
    task = api.running_task(endpoint)
    assert task is not None
    await asyncio.wait_for(entered.wait(), timeout=2)
    result.extend([await api.read_button(endpoint), await api.start_button(endpoint)])
    assert api.running_task(endpoint) is task and result[-1]["data"]["progress"] == 0
    finish.set()
    await task
    assert api.running_task(endpoint) is None
    result.append(await api.read_button(endpoint))
    assert result[-1]["data"]["progress"] == 100
    assert result[-1]["data"]["fields"]["ok"] == "yes"
    await api.start_button(endpoint)
    await api.running_task(endpoint)
    result.append(await api.read_button(endpoint))
    assert result[-1]["data"]["phase"] == "error" and calls == [0, 1]
    api.ButtonReport(owner, "GsButtonConfig").update(phase="running", progress=13, message="interrupted")
    result.append(await api.read_button(endpoint))
    assert result[-1]["data"]["phase"] == "error"
    persisted = json.loads(owner.CONFIG_PATH.read_bytes())["GsButtonConfig"]["data"]
    assert persisted["message"] == result[-1]["data"]["message"]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--worker", type=Path, help="Compare the exact packaged Loader worker")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--child", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--archive", type=Path, help=argparse.SUPPRESS)
    parser.add_argument(
        "--compare",
        type=Path,
        help="Compare the resulting JSON to another backend receipt",
    )
    args = parser.parse_args()
    if args.worker and args.reference:
        parser.error("--worker and --reference select different backends")
    if args.child is not None:

        def offline(event, _args):
            if event in {
                "socket.connect",
                "socket.getaddrinfo",
                "socket.bind",
                "subprocess.Popen",
            }:
                raise PermissionError("offline settings fixture")

        # Windows creates its loopback wakeup pair when initializing the event
        # loop. Install the audit hook before either backend is imported.
        runner = asyncio.Runner()
        runner.get_loop()
        sys.addaudithook(offline)
        resource_root = args.child / "data" if args.reference else args.child / "data/resources"
        resource_root.mkdir(exist_ok=True, parents=True)
        legacy = {"HelpMode": {"type": "GsStrConfig", "title": "legacy", "desc": "", "data": "light"}}
        (resource_root / "core_config.json").write_text(json.dumps(legacy), encoding="utf8")
        if args.reference:
            sys.path.insert(0, str(args.child))
            grant = nullcontext()
        else:
            sys.path.insert(0, str(args.archive))
            from sayu_compat import install
            from service_settings import management_scope

            install("probe", "cp", args.child / "data", source_root=args.child)
            grant = management_scope(writable=True)
        from contextvars import copy_context

        with runner, grant:
            report = {**probe(), "schema_cases": schema_cases(), "builtins": builtin_probe(),
                      "secret_mask": secret_mask_cases(),
                      "buttons": runner.run(button_probe(), context=copy_context())}
        if not args.reference:
            from port_errors import Unsupported
            from gsuid_core.utils.plugins_config.gs_config import all_config_list

            settings = all_config_list["typed config"]
            settings.get_config("GsStrConfig").data = "foreign"
            assert settings["GsStrConfig"].data == "old value"
            try:
                settings.set_config("GsStrConfig", "foreign")
            except Unsupported:
                pass
            else:
                raise AssertionError("ungranted settings mutation")
        args.output.write_text(
            json.dumps(report, indent=2, ensure_ascii=False), encoding="utf8"
        )
        return
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        command = [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            str(Path(__file__).resolve()),
            "--child",
            temp,
            "--output",
            str(args.output.resolve()),
        ]
        if args.reference:
            from contracts.support.reference import copy_reference

            copy_reference(args.reference, root)
            command += ["--reference", temp]
        else:
            from build_local import worker_archive

            archive = args.worker.resolve() if args.worker else root / "worker.pyz"
            if not args.worker:
                lock = json.loads((ROOT / "profiles/lock.json").read_bytes())["starrail"]
                archive.write_bytes(worker_archive(lock))
            command += ["--archive", str(archive)]
        subprocess.run(command, cwd=root, check=True)
    if args.compare and json.loads(args.compare.read_bytes()) != json.loads(
        args.output.read_bytes()
    ):
        raise SystemExit("native and Loader settings differ")


if __name__ == "__main__":
    main()
