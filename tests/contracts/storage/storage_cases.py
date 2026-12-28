"""Offline storage cases shared by the native and packaged configuration probes."""

import asyncio
from hashlib import sha256
import json
from typing import get_args


DAY = "2001-02-03"


def _append(store, root, trace, state):
    row = {"trace_id": trace, "state": state}
    store.enqueue_day_jsonl(
        root, trace,
        json.dumps({**row, "message": "中文"}, ensure_ascii=False) + "\n",
        json.dumps(row) + "\n", DAY,
    )


def storage_cases():
    from gsuid_core import config, data_store, day_jsonl_store as store
    from gsuid_core.utils.path_safety import PathEscapeError
    from gsuid_core.utils.plugins_config import gs_config as cfg, models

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
    from gsuid_core import data_store, day_jsonl_store as store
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
