"""Bind the native static checker and configuration views to one Loader generation."""

from pathlib import Path
import stat

from port_errors import Unsupported


def _plain(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
        raise Unsupported("linked or special plugin source")
    return path


class RuntimeViews:
    def __init__(self):
        from gsuid_core import _registry_scope
        from service_settings import _active_profile

        self.scope = _registry_scope
        self.profile = _active_profile

    def owner(self, name):
        self.scope.check()
        if self.profile is not None and isinstance(name, str):
            for key in (self.profile.name, self.profile.storage_name):
                if key.lower() == name.lower():
                    return key
        raise Unsupported("runtime information belongs to the current plugin")

    def active_source(self):
        self.owner(self.scope.plugin_key)
        return self.profile.storage_name

    def private_path(self, value):
        self.scope.check()
        path = Path(value).absolute()
        if any(":" in part for part in path.parts[1:]):
            raise Unsupported("invalid isolation scan root")
        # Explicit diagnostic fixtures belong under RES/<owner>/, never RES itself.
        return self.scope.archive_path(path)

    def root(self, value):
        self.scope.check()
        path = Path(value).absolute()
        return self.scope.PLUGINS_PATH if path == self.scope.PLUGINS_PATH else self.private_path(path)

    def entries(self, root):
        if root == self.scope.PLUGINS_PATH:
            # The directory and single-file forms can coexist on disk. Only
            # inspect the entry selected by the current service profile.
            name = self.active_source()
            entry = self.scope.candidate(root, name)
            paths = (entry,) if entry is not None and entry.exists() else ()
        else:
            paths = self.private_path(root).iterdir()
        for path in paths:
            yield _plain(path)

    def source(self, value):
        path = Path(value).absolute()
        if path.parent == self.scope.PLUGINS_PATH:
            if path.name != self.active_source():
                raise Unsupported("source outside active plugin")
            self.scope.check(path)
        else:
            path = self.private_path(path)
        return _plain(path)

    def meta(self, path):
        from gsuid_core.plugin_registry import PluginKindMeta, parse_plugin_manifest_text

        path = self.source(path)
        if not path.is_dir():
            return None
        project = _plain(path / "pyproject.toml")
        manifest = parse_plugin_manifest_text(
            project.read_text(encoding="utf-8") if project.is_file() else "",
            plugin_name=path.stem,
            has_meta_marker=_plain(path / "__meta_plugin__.py").is_file(),
            source_label=str(project),
        )
        if manifest.kind == "meta":
            return PluginKindMeta(kind="meta", plugin_name=path.stem, provides=manifest.provides or path.stem)
        return None

    def reader(self, plugin_path):
        # Validate package metadata once, not once for every Python module.
        root = self.source(plugin_path)

        def read(path):
            self.scope.check()
            if not path.is_relative_to(root) or ".." in path.parts or _plain(path).resolve() != path:
                raise Unsupported("module outside plugin source")
            return path.read_bytes()

        return read
