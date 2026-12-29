"""Limit skill discovery and editing to the active plugin and its private data."""

from pathlib import Path, PureWindowsPath
import shutil

from port_errors import Unsupported


def _plain(path):
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise Unsupported("linked skill paths are not supported")
    if path.exists() and not path.is_dir() and (not path.is_file() or path.stat().st_nlink != 1):
        raise Unsupported("expected a private skill file")


class SkillFiles:
    def __init__(self, source, plugin, check):
        from service_settings import _active_profile

        self.source = source / plugin
        self.plugin = plugin
        self.profile = _active_profile
        self.check = check

    def write(self):
        self.check()
        if self.profile is None:
            raise Unsupported("skill changes require a private management scope")
        self.profile._authorize()

    def _path(self, path, *, root=None):
        from gsuid_core.ai_core.resource import SKILLS_PATH

        self.check()
        path = Path(path).absolute()
        roots = (root,) if root is not None else (self.source, SKILLS_PATH)
        base = next((value for value in roots if path.is_relative_to(value)), None)
        if base is None or any(part in (".", "..") or ":" in part or part.endswith((" ", "."))
                              or PureWindowsPath(part).is_reserved() for part in path.relative_to(base).parts):
            raise Unsupported("skill is outside its authorized directory")
        if base.resolve() != base:
            raise Unsupported("redirected skill root")
        _plain(base)
        child = base
        for part in path.relative_to(base).parts:
            child /= part
            _plain(child)
        return path

    def scan(self, path):
        folder = self._path(path)
        if not folder.is_dir():
            return
        pending = [folder]
        while pending:
            for item in pending.pop().iterdir():
                _plain(item)
                if item.is_dir():
                    pending.append(item)

    def authorize_plugin(self, plugin):
        self.write()
        if plugin != self.plugin:
            raise Unsupported("cannot change another plugin's skill directories")

    def plugin_directory(self, path, plugin):
        self.authorize_plugin(plugin)
        self._path(path, root=self.source)

    def state(self, path):
        from gsuid_core.ai_core.resource import SKILLS_PATH

        self.check()
        state = SKILLS_PATH.parent / "skills_state.json"
        target = state if path is None or path == state else self._path(path, root=SKILLS_PATH)
        if target.suffix.lower() != ".json":
            raise Unsupported("skill state must be a JSON file")
        _plain(target)
        if target.resolve() != target or (target.exists() and not target.is_file()):
            raise Unsupported("skill state requires a regular private file")
        return target

    def save(self, path, payload):
        self.write()
        target = self.state(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.profile._replace_file(target, payload.encode("utf-8"))

    def editable(self, name):
        from gsuid_core.ai_core.resource import SKILLS_PATH
        from gsuid_core.ai_core.skills import skills

        self.write()
        if not name or name in (".", "..") or any(c in name for c in '/\\:\0*?<>|"'):
            raise Unsupported("not a skill directory name")
        folder = self._path(SKILLS_PATH / name, root=SKILLS_PATH)
        if folder != Path(skills[name].uri):
            raise Unsupported("skill name does not match its editable directory")
        self.scan(folder)
        return folder

    def update(self, name, content):
        folder = self.editable(name)
        self.profile._replace_file(folder / "SKILL.md", content.encode("utf-8"))

    def remove(self, name):
        folder = self.editable(name)
        if not (folder / "SKILL.md").is_file():
            raise Unsupported("missing skill document")
        shutil.rmtree(folder)

    def document(self, skill):
        self._path(Path(skill.uri) / "SKILL.md")

    def assets(self, skill):
        root = self._path(skill.uri)
        for item in (*skill.resources, *skill.scripts):
            self._path(item.uri, root=root)
