"""Exercise the pinned and packaged configuration managers in separate private processes."""

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path
from typing import get_args

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]


DAY = "2001-02-03"


def _append(store, root, trace, state):
    row = {"trace_id": trace, "state": state}
    store.enqueue_day_jsonl(
        root, trace,
        json.dumps({**row, "message": "中文"}, ensure_ascii=False) + "\n",
        json.dumps(row) + "\n", DAY,
    )


def storage_cases():
    from gsuid_core import config, data_store
    from gsuid_core import day_jsonl_store as store
    from gsuid_core.utils.path_safety import PathEscapeError
    from gsuid_core.utils.plugins_config import gs_config as cfg
    from gsuid_core.utils.plugins_config import models

    assert cfg.GSCData is models.GSCData
    assert cfg.GSC is models.GSC and cfg.GsStrConfig is models.GsStrConfig
    assert data_store.WEBCONSOLE_PATH == data_store.core_path / "webconsole"
    assert data_store.DIST_PATH == data_store.WEBCONSOLE_PATH / "dist"
    assert data_store.DIST_EX_PATH == data_store.RES / "dist"
    rows = {"type_keys": {
        name: get_args(getattr(config, name))
        for name in ("STR_CONFIG", "INT_CONFIG", "LIST_CONFIG", "DICT_CONFIG", "BOOL_CONFIG")
    }, "value_types": len(get_args(models.GSCData))}
    root = data_store.get_res_path(["probe", "archive"])
    day = store.day_dir(root, DAY)
    legacy = store.legacy_jsonl_path(root, DAY)
    legacy.write_text('{"trace_id":"aa","state":1}\nbroken\n[]\n{"trace_id":"aa","state":2}\n', "utf8")
    rows["legacy"] = [
        store.load_day_record(root, "aa", DAY), store.load_day_records(root, DAY + ".log"),
        list(store.iter_day_list_records(root, DAY)), store.count_day_records(root, DAY),
    ]
    _append(store, root, "AB-01", "running")
    _append(store, root, "AB-01", "done")
    store.flush_day_jsonl_writes()
    rows["initial_count"] = store.count_day_records(root, DAY)
    store.drain_day_jsonl_writes()
    _append(store, root, "bad-id", "last")
    _append(store, root, "?", "fallback")
    rows["shards"] = [
        store.count_day_records(root, DAY), store.load_day_records(root, DAY),
        list(store.iter_day_list_records(root, DAY, flush=False)),
        store.load_day_record(root, "AB-01", DAY),
        store.load_day_record(root, "aa", DAY),
        sorted(p.name for p in store.shard_files(day)),
        store.count_jsonl_lines(day / store.INDEX_NAME),
        list(store.iter_jsonl_records_reversed(day / store.INDEX_NAME, max_bytes=50)),
        (day / store.COUNT_NAME).is_file(),
    ]
    assert rows["initial_count"] == 1 and rows["shards"][0] == 3
    assert rows["shards"][3]["message"] == "中文"
    assert rows["shards"][4]["state"] == 2
    store.drain_day_jsonl_writes()
    legacy.unlink()
    (day / store.INDEX_NAME).unlink()
    rows["shard_fallback"] = [
        list(store.iter_day_list_records(root, DAY)),
        store.load_day_records(root, DAY), store.count_day_records(root, DAY),
    ]
    for invalid in ("../escape", "2023-02-29", "2023-01-01.log.log"):
        try:
            store.load_day_records(root, invalid)
        except PathEscapeError:
            continue
        raise AssertionError("invalid date accepted")
    (root / "2001-02-30").mkdir()
    legacy.write_text("{}\n", "utf8")
    rows["retention"] = [
        store.purge_expired_days(root, keep_days=0),
        store.purge_expired_days(root, keep_days=1),
        sorted(p.name for p in root.iterdir()),
    ]
    assert rows["retention"] == [0, 2, ["2001-02-30"]]
    return rows


async def storage_isolation(work, runtime):
    from gsuid_core import data_store
    from gsuid_core import day_jsonl_store as store
    from gsuid_core.config import CoreConfig, core_config
    from gsuid_core.utils.api.utils import cache_data
    from gsuid_core.utils.image.utils import sget
    from gsuid_core.utils.plugins_config import gs_config as cfg
    from port_errors import Unsupported
    from sayu_compat import install
    from service_settings import management_scope

    def denied(*actions):
        for action in actions:
            try:
                action()
            except Unsupported:
                continue
            raise AssertionError("ungranted storage operation")

    async def refused(operation):
        try:
            await operation
        except Unsupported:
            return
        raise AssertionError("retired cache operation succeeded")

    root = data_store.get_res_path(["probe", "records"])
    outside = work / "outside"
    denied(
        lambda: _append(store, outside, "ff", "bad"),
        lambda: store.load_day_records(outside, DAY),
        lambda: store.count_jsonl_lines(outside / "file.jsonl"),
        lambda: store.purge_expired_days(root, keep_days=1),
    )
    assert not outside.exists()
    with management_scope(writable=True):
        day = root / DAY
        day.mkdir()
        unrelated = day / "unrelated.txt"
        unrelated.write_text("keep", "utf8")
        denied(lambda: store.purge_expired_days(root, keep_days=1))
        assert unrelated.read_text("utf8") == "keep"
        manager = cfg.ConfigSetManager(root / "sets", {"value": cfg.GsStrConfig("", "", "init")})
        current = manager.get_config("a")
        assert current.set_config("value", "saved")
    url = "https://fixture.invalid/image"
    image_cache = data_store.get_res_path(["IMAGE_CACHE", "sget"])
    (image_cache / (sha256(url.encode()).hexdigest() + ".bin")).write_bytes(b"fixture")
    assert (await sget(url, use_cache=True)).content == b"fixture"
    entered, release = asyncio.Event(), asyncio.Event()

    @cache_data
    async def cached_value(name):
        if name == "delayed":
            entered.set()
            await release.wait()
        return {"name": name}

    assert await cached_value("warm") == {"name": "warm"}
    delayed = asyncio.create_task(cached_value("delayed"))
    await asyncio.wait_for(entered.wait(), 3)
    _append(store, root, "ff", "started")
    _append(store, root, "ff", "pending")
    rows = store.iter_day_list_records(root, DAY)
    assert next(rows)["state"] == "pending"
    _append(store, root, "ff", "saved")
    running = store._WRITER_THREAD
    # A startup failure can bypass the normal shutdown hook chain.
    await runtime._retire()
    assert not running.is_alive()
    release.set()
    await refused(delayed)
    assert not (data_store.data_cache_path / "cached_value" / "delayed.json").exists()
    await refused(cached_value("warm"))
    await refused(sget(url, use_cache=True))
    with management_scope(writable=True):
        denied(
            lambda: _append(store, root, "ff", "late"),
            lambda: store.load_day_records(root, DAY),
            lambda: next(rows),
            lambda: manager.get_config("a"), manager.clear_cache,
            CoreConfig, lambda: core_config.get_config("LANGUAGE"),
            current.get_raw_config, lambda: current["value"],
            lambda: current.set_config("value", "late"), lambda: cfg.pass_config,
        )
    install("probe", "cp", work / "data", source_root=work)
    from gsuid_core import day_jsonl_store as reopened
    from gsuid_core.utils.image.utils import sget as new_sget
    from gsuid_core.utils.plugins_config.gs_config import ConfigSetManager, GsStrConfig

    assert reopened is not store
    await refused(cached_value("another"))
    assert (await new_sget(url, use_cache=True)).content == b"fixture"
    assert reopened.load_day_record(root, "ff", DAY)["state"] == "saved"
    assert ConfigSetManager(root / "sets", {"value": GsStrConfig("", "", "")}).get_config_dict("a") == {
        "value": "saved",
    }


def config_cases():
    from gsuid_core.aps import scheduler
    from gsuid_core.config import core_config
    from gsuid_core.data_store import get_res_path
    from gsuid_core.utils.plugins_config.gs_config import ConfigSetManager, StringConfig
    from gsuid_core.utils.plugins_config.models import GsStrConfig

    root = get_res_path("config-sets-probe")
    before = {job.id for job in scheduler.get_jobs()}

    def template(title="Title"):
        return {"field": GsStrConfig(title, "Desc", "初始", secret=True)}

    base = root / "flat"
    m = ConfigSetManager(base, template(), "_probe")
    rows = {"before": [base.exists(), m.list_available(), m.exists("a")]}
    rows["create"] = [
        m.create_default("b"),
        m.create_default("a"),
        m.create_default("a"),
    ]
    a = m.get_config("a")
    rows["cache"] = [m.get_config("a") is a, a.config_name, list(m.get_all_configs())]
    disk = base / "a.json"

    def data(path):
        return json.loads(path.read_bytes())["field"]["data"]

    a.get_config("field").data = "内存"
    flush = [data(disk)]
    core_config.lazy_write_config()
    flush.append(data(disk))
    a.write_config()
    flush.append(data(disk))
    a.set_config("field", "显式更新")
    flush.append(data(disk))
    rows["flush"] = flush
    raw = json.loads(disk.read_bytes())
    raw["field"]["data"] = "复制样本"
    original = json.dumps(raw, indent=7, ensure_ascii=False).encode("utf-8") + b"\n"
    disk.write_bytes(original)
    rows["copy"] = [
        m.copy(" a ", " c "),
        (base / "c.json").read_bytes() == original,
        disk.read_bytes() == original,
        m.copy("a", "c"),
        m.copy("missing", "d"),
        m.copy("a", " "),
        m.copy("a", "a"),
        m.copy("", "d"),
        m.copy("a", "d+e"),
    ]
    cached_value = m.get_config("a")["field"].data
    m.drop_cache("a")
    refreshed = m.get_config("a")
    raw["field"]["data"] = "再次更新"
    disk.write_text(json.dumps(raw), encoding="utf8")
    m.clear_cache()
    rows["reload"] = [
        cached_value,
        refreshed["field"].data,
        m.get_config("a") is a,
        a["field"].data,
    ]
    second = ConfigSetManager(root / "other", template(), "_probe")
    rebound = second.get_config("a")
    distinct = ConfigSetManager(root / "extra", template(), "_separate").get_config("a")
    rows["same_name"] = [
        a is rebound,
        a.CONFIG_PATH == root / "other/a.json",
        m.get_config("a") is rebound,
        rebound["field"].data,
        distinct is rebound,
    ]
    rows["delete"] = [
        m.delete("missing"),
        m.delete("c"),
        m.exists("c"),
        m.list_available(),
    ]

    class Nested(ConfigSetManager):
        def _get_config_path(self, config_name):
            return self._base_path / config_name / "settings.json"

        def _list_configs(self):
            return sorted(
                path.parent.name for path in self._base_path.glob("*/settings.json")
            )

    nested = Nested(root / "nested", template())
    rows["subclass"] = [
        nested.create_default("red"),
        nested.copy("red", "blue"),
        list(nested.get_all_configs()),
        nested.exists("blue"),
        nested.delete("red"),
        nested.list_available(),
    ]
    relative = ConfigSetManager(Path("."), template(), "_relative")
    seed = StringConfig("relative_seed", Path("probe-source.json"), template())
    seed.set_config("field", "相对路径")
    rows["relative"] = [
        relative.get_config_dict("probe-source"),
        relative.copy("probe-source", "probe-copy"),
        StringConfig(
            "relative_moved",
            [Path("probe-copy.json"), Path("probe-moved.json")],
            template(),
        )["field"].data,
        relative.exists("probe-copy"),
        relative.exists("probe-moved"),
    ]
    first, second, final = [
        root / f"{name}.json" for name in ("first", "second", "final")
    ]
    for name, path in [("first", first), ("second", second)]:
        StringConfig("seed_" + name, path, template()).set_config("field", name)
    picked = StringConfig("migration", [first, second, final], template())
    rows["migrate_first"] = [
        picked["field"].data,
        first.exists(),
        second.exists(),
        data(final),
    ]
    retained = StringConfig("migration", [second, final], template())
    rows["migrate_existing"] = [
        retained is picked,
        second.exists(),
        data(second),
        data(final),
    ]
    unreadable = root / "unreadable.json"
    unreadable.write_bytes(b"\xff")
    recovered = StringConfig(
        "unreadable", [unreadable, root / "recovered.json"], template()
    )
    rows["migrate_invalid_utf8"] = [
        unreadable.read_bytes().hex(),
        recovered["field"].data,
    ]
    left = StringConfig("from_left", root / "left.json", template("Old left"))
    right = StringConfig("from_right", root / "right.json", template("Old right"))
    left.set_config("field", "左")
    right.set_config("field", "右")
    cached = retained.get_config("field")
    retained.migrate_from([left, right])
    assert cached is retained["field"] and cached.data == "右"
    rows["migrate_from"] = [
        data(final),
        retained["field"].title,
        json.loads(left.CONFIG_PATH.read_bytes()),
        json.loads(right.CONFIG_PATH.read_bytes()),
    ]
    rows["new_jobs"] = sorted({job.id for job in scheduler.get_jobs()} - before)
    return rows


def framework_store(*, isolated):
    import gsuid_core.config as framework

    store = framework.plugin_config_store
    if isolated:
        from port_errors import Unsupported

        for view in (store, framework.PluginConfigStore()):
            try:
                view.set("contract-config-set", {"priority": 1})
            except Unsupported:
                continue
            raise AssertionError("foreign configuration was writable")
        return {"available": True, "foreign_write": "denied"}
    key = "contract-config-set"
    path = framework.PLUGINS_CONFIGS_PATH / (key + ".json")
    store.set(key, {"sample": 1})
    first = path.exists()
    framework.core_config.lazy_write_config()
    samples = [json.loads(path.read_bytes())["sample"]]
    store.get(key)["sample"] = 2
    store.save_dirty()
    samples.append(json.loads(path.read_bytes())["sample"])
    store.mark_dirty(key)
    store.save_dirty()
    samples.append(json.loads(path.read_bytes())["sample"])
    store.get_all()[key]["sample"] = 3
    store.save_all()
    samples.append(json.loads(path.read_bytes())["sample"])
    legacy = "contract-legacy"
    framework.core_config.config["plugins"] = {
        key: {"sample": "obsolete"},
        legacy: {"sample": 4},
    }
    framework.core_config.write_config()
    saved_before_migration = framework.CONFIG_PATH.read_bytes()
    reloaded = framework.PluginConfigStore()
    migration = {
        "existing": reloaded.get(key)["sample"],
        "new": reloaded.get(legacy)["sample"],
        "backup_matches": framework.CONFIG_PATH.with_name(
            "config_backup.json"
        ).read_bytes()
        == saved_before_migration,
        "old_key_removed": "plugins"
        not in json.loads(framework.CONFIG_PATH.read_bytes()),
    }
    return {
        "available": True,
        "before_flush": first,
        "flushed": samples,
        "legacy_migration": migration,
    }


def child(work, archive):
    def offline(event, args):
        if event in {
            "socket.connect",
            "socket.getaddrinfo",
            "socket.bind",
            "subprocess.Popen",
        }:
            raise PermissionError("offline configuration fixture")

    runner = asyncio.Runner()
    runner.get_loop()
    sys.addaudithook(offline)
    sys.path.insert(0, str(archive or work))
    if archive:
        from plugin_runtime import PluginRuntime
        from sayu_compat import install
        from service_settings import management_scope

        install("probe", "cp", work / "data", source_root=work)
        runtime = PluginRuntime(work / "data")
        runtime.install(work, "probe")
        grant = management_scope(writable=True)
    else:
        grant = nullcontext()
    with runner:
        with grant:
            shared = {**config_cases(), **storage_cases()}
            framework = framework_store(isolated=bool(archive))
        if archive:
            runner.run(storage_isolation(work, runtime))
        return {"shared": shared, "framework_store": framework}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--child", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--archive", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        args.output.write_text(
            json.dumps(child(args.child, args.archive), ensure_ascii=False, indent=2),
            encoding="utf8",
        )
        return
    from contracts.support.reference import COMMIT, copy_reference

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        command = [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            str(Path(__file__).resolve()),
            "--child",
            tmp,
            "--output",
            str(args.output.resolve()),
        ]
        if args.reference:
            provenance = {
                "reference": COMMIT,
                **copy_reference(args.reference, work),
            }
        else:
            from build_local import worker_archive

            spec = json.loads((ROOT / "profiles/lock.json").read_bytes())["starrail"]
            blob = args.worker.read_bytes() if args.worker else worker_archive(spec)
            if args.worker and hashlib.sha256(blob).hexdigest() != args.sha256:
                parser.error("worker digest mismatch")
            archive = work / "worker.pyz"
            archive.write_bytes(blob)
            provenance = {"worker_sha256": hashlib.sha256(blob).hexdigest()}
            command += ["--archive", str(archive)]
        env = {**os.environ, "HOME": tmp, "USERPROFILE": tmp}
        subprocess.run(command, cwd=work, env=env, check=True)
    receipt = json.loads(args.output.read_bytes())
    receipt["runtime"] = {**provenance, "python": sys.version.split()[0]}
    args.output.write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf8"
    )
    if args.compare:
        reference = json.loads(args.compare.read_bytes())
        assert reference["runtime"]["reference"] == COMMIT
        differences = sorted(
            k
            for k in reference["shared"] | receipt["shared"]
            if reference["shared"].get(k) != receipt["shared"].get(k)
        )
        if differences:
            raise SystemExit(f"configuration manager differences: {differences}")
        print(f"matched {len(receipt['shared'])} shared configuration observations")


if __name__ == "__main__":
    main()
