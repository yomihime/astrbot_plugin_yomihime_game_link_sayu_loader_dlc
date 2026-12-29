"""Give the current test owner an existing profile through the public ORM."""

from gsuid_core.sv import SV
from gsuid_core.utils.database.models import GsUser

if __package__:
    from .fixture_role_ids import NOTE_PROFILE
else:
    from contracts.mys.fixture_role_ids import NOTE_PROFILE


service = SV("Stored device fixture", area="DIRECT")


@service.on_prefix("fixtureprofile", prefix=False, block=True)
async def store_device_profile(bot, ev):
    assert ev.text in ("existing", "missing")
    fields = {"device_info": NOTE_PROFILE}
    if ev.text == "missing":
        fields["fp"] = None
    owner = {"user_id": ev.user_id, "bot_id": ev.bot_id}
    await GsUser.update_data_by_xx(owner, **fields)
    row = await GsUser.base_select_data(**owner)
    assert row.device_info == NOTE_PROFILE
    assert (row.fp is None) == (ev.text == "missing")
    await bot.send("profile stored")
