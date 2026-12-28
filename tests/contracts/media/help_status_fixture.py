"""Current help and status samples using a private profile without system telemetry."""

from contextlib import nullcontext
from hashlib import sha256
import json
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch


def pixels(image):
    with image:
        return [image.mode, image.size, sha256(image.tobytes()).hexdigest()]


async def denied(call):
    from port_errors import Unsupported

    try:
        await call
    except Unsupported:
        return
    raise AssertionError("status read without a grant")


async def observe_status(runtime, work):
    from PIL import Image
    from gsuid_core.help import draw_core_help as core
    from gsuid_core.sv import Plugins

    if runtime is None:
        # Never import the native psutil provider, even during module setup.
        async def unavailable():
            raise AssertionError("unexpected system query")

        blocker = ModuleType("gsuid_core.status.get_hw")
        for name in ("cpu", "memory", "disk", "swap", "network"):
            setattr(blocker, f"get_{name}_info", unavailable)
        sys.modules[blocker.__name__] = blocker
    from gsuid_core.status import draw_status as card
    from gsuid_core.status.utils import generate_y_ticks
    from gsuid_core import global_val as counters
    from gsuid_core.models import Event

    data = await core.get_help_data()
    assert (
        data
        == await core.get_master_help_data()
        == json.loads(core.HELP_DATA.read_bytes())
    )
    data.clear()
    assert await core.get_help_data()
    result = {
        "catalog": sha256(core.HELP_DATA.read_bytes()).hexdigest(),
        "help_mode": core.help_mode,
        "texture_root": card.TEXT_PATH.name,
        "textures": {
            p.name: sha256(p.read_bytes()).hexdigest() for p in card.TEXT_PATH.iterdir()
        },
        "colors": [
            card.BLACK,
            card.GREY,
            card.HINT_COLOR,
            card.SE_COLOR,
            card.THEME_COLOR,
        ],
        "ticks": [
            generate_y_ticks(values)
            for values in ([], [0], [0.45, 3.4], [10] * 7, [321, 9])
        ],
        "bar": pixels(card.draw_bar("样本", "Example", {"test": "#2277BB"})),
        "badges": [
            pixels(card.draw_badge("样本", value, 5))
            for value in (1, 5, 12, "跳过", 100000)
        ],
        "duration": pixels(card.draw_badge("耗时", 3641.2, is_time=True)),
        "ring": [pixels(card.draw_ring(value)) for value in (0, 42.25, 109)],
        "meter": pixels(card.draw_hw_status_bar("样本", 25, "模拟输入")),
        "curve": pixels(card.draw_curve({"black": [1, 3, 7], (10, 42, 80): [3, 0, 2]})),
        "trends": pixels(
            card.draw_curve_img(
                {
                    "bot_send": list(range(60)),
                    "bot_user_count": [12, 10],
                    "all_bots_user_count": [],
                    "all_bots_send": [42, 20, 0],
                }
            )
        ),
        "bg": pixels(card.draw_bg(720, 1200)),
        "activity": pixels(
            card.draw_data_analysis2(
                dict(
                    DAU="2",
                    DAG="1",
                    MAU="3",
                    OutUser="12%",
                    NewGroup="0",
                    DAU_MAU="75%",
                )
            )
        ),
    }
    custom = work / "custom-bg.png"
    Image.new("RGB", (256, 320), (45, 120, 76)).save(custom)
    settings = card.status_config

    def configure(key):
        if key in {"CustomBg", "CustomIcon"}:
            return SimpleNamespace(data=True)
        if key in {"CustomBgPath", "CustomIconPath"}:
            return SimpleNamespace(data=str(custom))
        return settings.get_config(key)

    overrides = SimpleNamespace(get_config=configure)
    with patch.object(card, "status_config", overrides):
        result["custom_bg"] = pixels(card.draw_bg(300, 640))

    async def titles():
        result["title"] = pixels(await card.draw_title())
        with patch.object(card, "status_config", overrides):
            result["custom_title"] = pixels(await card.draw_title())

    try:
        await core.draw_core_help(6)
    except ValueError as error:
        result["unregistered"] = type(error).__name__
    else:
        raise AssertionError("unregistered core_command unexpectedly available")
    event = Event(
        bot_id="fixture", bot_self_id="adapter", user_type="direct", user_id="reader"
    )
    if runtime:
        from gsuid_core.status import get_hw
        from port_errors import Unsupported
        from service_settings import management_scope

        await denied(card.draw_status(event))
        await denied(card.draw_title())
        with patch.object(core, "HELP_DATA", work.parent / "absent"):
            await denied(core.get_help_data())
        try:
            card.draw_bg(4000, 4000)
        except Unsupported:
            pass
        else:
            raise AssertionError("oversized status canvas")
        for name in ("cpu", "memory", "disk", "swap", "network"):
            await denied(getattr(get_hw, f"get_{name}_info")())
        with management_scope(writable=True):
            Plugins("core_command", force_prefix=["!"])
            async with runtime.orm.startup():
                await runtime.orm.databases.create_core_tables()
                await titles()
                custom = work.parent / "outside"
                with patch.object(card, "status_config", overrides):
                    await denied(card.draw_title())
                    try:
                        card.draw_bg(480, 480)
                    except Unsupported:
                        pass
                    else:
                        raise AssertionError("status background escaped the profile")
    else:
        from gsuid_core.utils.database import base_models as base

        Plugins("core_command", force_prefix=["!"])
        await base.init_database()
        from gsuid_core.utils.database import startup

        try:
            await startup.create_core_tables()
            await titles()
        finally:
            await base.engine.dispose()

    with runtime.orm.history.delivery(event) if runtime else nullcontext():
        yesterday = SimpleNamespace(
            receive=12, send=7, image=1, command=4, user_count=6, group_count=9
        )
        counters.get_platform_val("fixture", "adapter").update(
            receive=20, send=5, image=1
        )
        result["counters"] = pixels(
            card.draw_data_analysis1("fixture", "adapter", yesterday)
        )
        counters.bot_traffic.update(
            max_qps=9,
            max_runtime=13.4,
            max_runtime_func="fixture",
            max_wait_time=0.5,
            total_time=15,
            max_time=26,
        )
        result["traffic"] = pixels(card.draw_traffic_analysis())
    for theme, pm in (("dark", 6), ("light", 1)):
        core.help_mode = theme
        result[theme] = sha256(await core.draw_core_help(pm)).hexdigest()
    return result
