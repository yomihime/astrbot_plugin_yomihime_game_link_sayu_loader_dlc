"""One managed plugin with a configurable service, command and bundled page."""

from gsuid_core.data_store import RES
from gsuid_core.sv import SV
from gsuid_core.utils.database.base_models import BaseIDModel
from gsuid_core.utils.plugins_config.gs_config import GsStrConfig, StringConfig
from gsuid_core.webconsole import GsAdminModel, site
from gsuid_core.webconsole.plugin_page import register_plugin_page


service = SV("menu")
config = StringConfig("Settings", RES / "menu.json", {
    "greeting": GsStrConfig("Header", "Welcome text", "Hello"),
    "token": GsStrConfig("Example", "Synthetic value", "demo", secret=True),
})
page = register_plugin_page(title="Menu", static_dir="web")


class MenuItem(BaseIDModel, table=True):
    label: str


@site.register_admin
class MenuAdmin(GsAdminModel):
    model = MenuItem


@service.on_fullmatch("view-menu")
async def show_menu(bot, event):
    await bot.send(config.get_config("greeting").data)
