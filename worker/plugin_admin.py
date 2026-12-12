"""Keep admin model and page declarations local to their worker generation."""

from pathlib import Path
import sys
from typing import Any

from pydantic import BaseModel


class PageSchema(BaseModel):
    label: str
    icon: str


class GsAdminModel:
    model: Any = None
    pk_name: str = "id"
    page_schema: Any = None


def install_admin(package, source, plugin):
    plugin_root = (Path(source) / plugin).resolve()

    def get_caller_plugin_name():
        try:
            caller = Path(sys._getframe(2).f_code.co_filename).resolve()
        except ValueError:
            return None
        return plugin if caller.is_relative_to(plugin_root) else None

    class Site:
        def __init__(self):
            self.plugins_page = {}
            self._registered = {}
            self.is_start = False

        def register_admin(self, *admin_cls, _ADD=False):
            name = get_caller_plugin_name()
            if name and not _ADD:
                self.plugins_page.setdefault(name, []).extend(admin_cls)
            else:
                self._registered.update((cls, None) for cls in admin_cls if cls)
                for key in tuple(self._registered):
                    if key in self.plugins_page:
                        self._registered[key] = self._registered.pop(key)
            return admin_cls[0]

    webconsole = package("gsuid_core.webconsole")
    module = package("gsuid_core.webconsole.mount_app")
    module.PageSchema = PageSchema
    module.GsAdminModel = GsAdminModel
    module.get_caller_plugin_name = get_caller_plugin_name
    module.Site = Site
    webconsole.site = module.site = Site()
