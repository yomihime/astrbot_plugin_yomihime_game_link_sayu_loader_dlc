"""Exercise role preferences from an ordinary private command, without delivery jobs."""

from gsuid_core.sv import SV
from gsuid_core.utils.database.config_switch import set_database_value
from gsuid_core.utils.database.models import GsBind, GsPush

service = SV("Private role settings")


@service.on_fullmatch(("remember", "inspect", "forget"), prefix=False)
async def settings(bot, ev):
    actor, adapter = ev.user_id, ev.bot_id
    if ev.command == "remember":
        assert await GsBind.insert_uid(actor, adapter, "101") == 0
    role = await GsBind.get_uid_by_game(actor, adapter)
    if not role:
        await bot.send("unbound")
        return
    if ev.command == "remember":
        result = await set_database_value(GsPush, "gs", "gs开启", "体力", role, adapter, "on")
        assert result == "✅体力推送\n📝已设置为on"
    row = await GsPush.select_data_by_uid(role)
    assert row.bot_id == adapter and row.uid == role
    if ev.command == "forget":
        assert await GsPush.delete_row(uid=role) == 1
        assert await GsPush.select_data_by_uid(role) is None
        assert await GsBind.delete_uid(actor, adapter, role) == 0
        await bot.send("removed")
        return
    await bot.send(f"{row.resin_push}/{row.resin_value}")
