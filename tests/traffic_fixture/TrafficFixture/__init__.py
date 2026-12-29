"""A plugin that keeps a per-bot command index and reads it back by day."""

from copy import deepcopy
from datetime import date, timedelta

from sqlalchemy.exc import IntegrityError

from gsuid_core import global_val as counts
from gsuid_core.global_val import bot_loaded, bot_traffic, bot_val
from gsuid_core.server import on_core_start_before
from gsuid_core.utils.database import startup
from gsuid_core.utils.database.auth_models import WebUser
from gsuid_core.utils.database.global_val_models import CoreDataAnalysis, CoreDataSummary, CoreTraffic, DataType

observed = {}
ADDRESS = "operator@example.invalid"
RANDOM_NAME = "7effb158-b831-44de-826a-37375a8212ab"


@on_core_start_before(priority=-70)
async def seed():
    startup.import_database_models()
    await CoreDataAnalysis.upsert_command_counts([
        CoreDataAnalysis(
            data_type=DataType.USER, target_id="probe", date=date.today(),
            bot_id="fixture", bot_self_id="one", command_name=RANDOM_NAME, command_count=3,
        ),
    ])
    observed["before"] = len(await CoreDataAnalysis.select_rows(command_name=RANDOM_NAME))
    assert observed["before"] == 1


@on_core_start_before(priority=-55)
async def inspect_tables():
    assert not await CoreDataAnalysis.select_rows(command_name=RANDOM_NAME)
    assert await startup.purge_uuid4_command_stats() is None
    entry = await WebUser.get_user_by_email(ADDRESS)
    observed["reopened"] = entry is not None
    if entry is None:
        entry = await WebUser.create_user(ADDRESS, "before", "fixture")
        assert entry.role == "user" and entry.avatar is None
    else:
        assert entry.name == "after" and entry.password_hash == "changed"
    observed["changes"] = [
        await WebUser.update_name(ADDRESS, "middle"),
        await WebUser.update_user_info(ADDRESS, name="after"),
        await WebUser.update_password(ADDRESS, "changed"),
        await WebUser.update_avatar(ADDRESS, "https://example.invalid/sample.png"),
        await WebUser.update_name("absent@example.invalid", "missing"),
    ]
    entry = await WebUser.get_user_by_email(ADDRESS)
    assert entry.password_hash == "changed" and entry.name == "after" and entry.avatar.endswith("sample.png")
    observed["role"] = entry.role


async def exercise(reopen):
    assert observed["reopened"] is reopen and observed["role"] == "user"
    today = date.today()
    yesterday = today - timedelta(days=1)
    key = ("fixture", "one")
    assert not bot_val and not bot_loaded
    # Accumulate live events before the asynchronous database read finishes.
    values = counts.get_platform_val(*key)
    values.update(receive=3, send=2, command=2, image=1, user={"u": {"run": 2}}, group={"g": {"run": 2}})
    for kind, target in ((DataType.USER, "u"), (DataType.GROUP, "g")):
        counts.mark_command_dirty(*key, kind, target, "run")
    bot_traffic.update(max_qps=2.5, total_count=3, total_time=0.75, max_runtime=0.5, max_runtime_func="run")
    assert await counts.load_all_global_val() and await counts.load_bot_max_qps()
    assert await counts.load_all_global_val() and await counts.load_bot_max_qps()
    expected = 2 if reopen else 1
    assert bot_val["fixture"]["one"]["user"]["u"]["run"] == 2 * expected
    assert bot_traffic["total_count"] == 3 * expected
    counts.get_platform_val("fixture", "two")["receive"] += 1
    await counts.save_global_val(*key)
    await counts.save_all_global_val()
    await counts.save_all_global_val()
    assert await counts.save_bot_max_qps()
    try:
        await CoreTraffic.batch_insert_data([CoreTraffic(date=today, total_count=-1)])
    except IntegrityError as error:
        duplicate = type(error.orig).__name__
    else:
        raise AssertionError("duplicate day accepted")
    current, = await CoreTraffic.select_rows(date=today)
    assert current.total_count == 3 * expected
    assert not counts.bot_dirty["fixture"]["one"] and not counts.bot_load_failed
    assert len(counts.bot_summary_saved["fixture"]) == 2
    totals = await CoreDataAnalysis.get_daily_command_totals(today, today)
    assert totals == {today.isoformat(): 2 * expected}
    result = dict(
        startup=observed,
        live=deepcopy(await counts.get_global_val(*key, day=0)),
        rolled=await counts.get_sp_val(*key, yesterday),
        traffic=bot_traffic.copy(), loaded=sorted(bot_loaded), duplicate=duplicate,
        all_bots=await CoreDataSummary.get_all_bots(),
        combined=await counts.get_global_val(None, None),
        users=await CoreDataAnalysis.sum_user_commands_between(today, today + timedelta(days=1)),
        totals=totals, metrics=await CoreDataAnalysis.calculate_dashboard_metrics(*key),
    )
    assert result["combined"]["receive"] == 4 * expected
    assert result["rolled"]["receive"] == (3 if reopen else 0)
    if not reopen:
        counts.mark_command_dirty(*key, DataType.USER, "u", "run")
        await counts.rollover_global_val()
        assert not bot_loaded and not bot_val and not bot_traffic["total_count"]
        result["previous"] = await counts.get_global_val(*key, day=1)
        assert result["previous"]["user"] == {"u": {"run": 2}}
    else:
        counts.clear_runtime_global_val()
        assert not bot_loaded and not bot_val and not counts.bot_summary_saved
        assert await counts.load_all_global_val()
        assert bot_val["fixture"]["one"]["receive"] == 6
    rows = await CoreTraffic.select_rows(date=yesterday)
    assert len(rows) == 1 and rows[0].total_count == 3
    return result
