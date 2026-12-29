"""Plugin registration through the shared app, the site and PluginAPI."""

from fastapi import Depends
from gsuid_core.webconsole.app_app import app
from gsuid_core.webconsole.mount_app import GsAdminModel, PageSchema, site
from gsuid_core.webconsole.plugin_page import PluginAPI, api_ok, register_plugin_page, list_plugin_pages
from gsuid_core.webconsole.static_serve import FrontendDist, build_console_fonts_router, build_frontend_router
from gsuid_core.webconsole.web_api import ApiResponse, require_auth_header, require_admin, require_admin_header


@site.register_admin
class Menu(GsAdminModel):
    page_schema = PageSchema(label="Menu", icon="book")


page = register_plugin_page(
    title="Menu", title_i18n={"en_us": "Settings", "ja": "設定"},
    description="Details", icon=" menu ", static_dir="web",
)
holder = FrontendDist(page.static_dir)
app.include_router(build_frontend_router(holder), prefix="/embedded")
app.include_router(build_console_fonts_router(page.static_dir / "fonts"))
public = PluginAPI(auth=False, tag="Example")
private = PluginAPI()
protected = []


@public.post("/preview")
@public.get("preview")
@public.patch("preview")
@public.put("preview")
@public.delete("preview")
async def preview():
    return api_ok([item["id"] for item in list_plugin_pages()])


@app.get("/api/example/public")
async def index():
    return ApiResponse(data=page.title)


@private.get("/private")
@app.get("/api/example/header", dependencies=[Depends(require_auth_header)])
@app.get("/api/example/admin", dependencies=[Depends(require_admin)])
@app.get("/api/example/admin-header", dependencies=[Depends(require_admin_header)])
async def restricted():
    protected.append(True)
    raise AssertionError("protected callback ran without a login")
