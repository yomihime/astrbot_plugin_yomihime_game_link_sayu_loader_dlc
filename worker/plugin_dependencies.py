"""Profile-local dependency checks from gsuid_core.server.

GPL-3.0, see licenses/gsuid_core-COPYING.txt. Worker environments are sealed.
"""

from importlib import metadata
import json
from pathlib import Path
import stat
import sysconfig
import tempfile
import time
import tomllib

from packaging.requirements import InvalidRequirement, Requirement
from packaging.version import InvalidVersion

from port_errors import Unsupported


def _install_sync_marker(supervisor, scope, storage):
    """Keep a real pending request under this profile, never the Host's repository."""
    supervisor.REPO_ROOT = Path(storage).absolute().parent
    marker = Path(storage).absolute() / supervisor.PENDING_DEP_SYNC_FILE

    def pending_dep_sync_path():
        scope.check()
        if marker.resolve() != marker:
            raise Unsupported("linked dependency marker")
        try:
            info = marker.lstat()
        except FileNotFoundError:
            return marker
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Unsupported("invalid dependency marker")
        return marker

    def has_pending_dep_sync():
        return pending_dep_sync_path().is_file()

    def mark_pending_dep_sync(reason):
        scope.manage()
        path = pending_dep_sync_path()
        payload = json.dumps({"reason": reason, "at": time.time()}).encode()
        temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
        pending = Path(temp.name)
        try:
            with temp:
                temp.write(payload)
            scope.manage()
            pending.replace(pending_dep_sync_path())
        finally:
            pending.unlink(missing_ok=True)

    def clear_pending_dep_sync():
        scope.manage()
        pending_dep_sync_path().unlink(missing_ok=True)

    supervisor.pending_dep_sync_path = pending_dep_sync_path
    supervisor.has_pending_dep_sync = has_pending_dep_sync
    supervisor.mark_pending_dep_sync = mark_pending_dep_sync
    supervisor.clear_pending_dep_sync = clear_pending_dep_sync


def install_dependency_checks(server, layout, scope):
    from gsuid_core import data_store, supervisor
    from gsuid_core.logger import logger
    from gsuid_core.utils.plugins_config.gs_config import core_plugins_config
    from plugin_dependency_plan import build_dep_install_cmd, package_index_url

    _install_sync_marker(supervisor, scope, data_store.gs_data_path)

    def execute_cmd(cmd_list):
        scope.check()
        raise Unsupported("process execution is unavailable in a sealed worker")

    server.package_index_url = package_index_url
    server.build_dep_install_cmd = build_dep_install_cmd
    server.execute_cmd = execute_cmd
    server.auto_install_dep = core_plugins_config.get_config("AutoInstallDep").data
    server.auto_update_dep = core_plugins_config.get_config("AutoUpdateDep").data
    server.ignore_dep = {"python", "fastapi", "pydantic", "gsuid-core", "toml", "packaging"}
    server.installed_dependencies = {}
    server._pending_install = []
    server._pending_update = []

    def refresh_installed_dependencies():
        scope.check()
        # Restrict discovery to the worker's interpreter. A plugin's import
        # paths can also contain unrelated or synthetic distribution records.
        paths = dict.fromkeys(sysconfig.get_path(key) for key in ("purelib", "platlib"))
        versions = {}
        for dist in metadata.distributions(path=list(paths)):
            fields = dist.metadata
            if fields and fields.get("Name"):
                versions[server.normalize_name(fields["Name"])] = fields.get("Version")
        scope.check()
        server.installed_dependencies = versions
        return versions

    def process_dependencies(dependency_list, update=False, always_upgrade=False):
        scope.manage()
        for dep in dependency_list:
            try:
                req = Requirement(dep)
                name = server.normalize_name(req.name)
                if name in server.ignore_dep:
                    continue
                if name not in server.installed_dependencies:
                    server._pending_install.append(dep)
                elif always_upgrade or (update and server.installed_dependencies[name] not in req.specifier):
                    server._pending_update.append(dep)
            except (InvalidRequirement, InvalidVersion, TypeError):
                logger.warning("Invalid plugin dependency")

    def check_pyproject(pyproject):
        scope.manage()
        path = Path(pyproject).absolute()
        if path != layout.root / "pyproject.toml":
            raise Unsupported("dependency manifest outside this profile")
        scope.check(layout.root)
        try:
            raw = path.read_text(encoding="utf8")
            if "extend-exclude = '''" in raw:
                raw = raw.replace("extend-exclude = '''", "").replace("'''", "", 1)
            config = tomllib.loads(raw)
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            logger.error("Invalid plugin dependency manifest")
            return
        if not (server.auto_install_dep or server.auto_update_dep):
            return
        if "project" in config:
            project = config["project"]
            if not isinstance(project, dict):
                logger.warning("Invalid plugin project table")
                return
            for field, update, upgrade in (
                ("gscore_auto_update_dep", True, False),
                ("gscore_auto_upgrade_dep", False, True),
                ("dependencies", server.auto_update_dep, False),
            ):
                items = project.get(field, [])
                if isinstance(items, list):
                    process_dependencies(items, update=update, always_upgrade=upgrade)
                else:
                    logger.warning("Invalid plugin dependency list")
        else:
            dependencies = []
            poetry = config
            for key in ("tool", "poetry", "dependencies"):
                poetry = poetry.get(key, {})
                if not isinstance(poetry, dict):
                    logger.warning("Invalid Poetry dependency table")
                    return
            for name, version in poetry.items():
                if name.lower() == "python":
                    continue
                if isinstance(version, dict):
                    version = version.get("version", "*")
                if isinstance(version, str):
                    if version.startswith("^"):
                        version = "~=" + version[1:]
                    dependencies.append(name if version == "*" else name + version)
            process_dependencies(dependencies, update=server.auto_update_dep)

    def has_pending_installs():
        scope.check()
        return bool(server._pending_install or server._pending_update)

    def install_packages(packages, upgrade=False):
        scope.check()
        if packages:
            raise Unsupported("installing packages requires a new worker environment")

    def flush_pending_installs():
        if has_pending_installs():
            raise Unsupported("cannot install queued dependencies into a sealed worker")

    server.check_pyproject = check_pyproject
    server.process_dependencies = process_dependencies
    server.has_pending_installs = has_pending_installs
    server.refresh_installed_dependencies = refresh_installed_dependencies
    server.install_packages = install_packages
    server.flush_pending_installs = flush_pending_installs
