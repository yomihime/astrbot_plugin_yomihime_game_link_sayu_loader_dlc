"""Plugin settings backed by the pinned GsCore tagged msgspec schema.

plugin_config_models.py comes from gsuid_core/utils/plugins_config/models.py,
commit 167b37c9b27d79baca419bbf812cb92726524317, GPL-3.0. The worker ships
licenses/gsuid_core-COPYING.txt. Only plugin-owned configuration is registered.
"""

from copy import copy, deepcopy
from datetime import date
import errno
from importlib import import_module
import hashlib
import os
from pathlib import Path, PureWindowsPath
import pkgutil
import shutil
import sys
import tempfile
from threading import RLock
import time
from types import MappingProxyType
from typing import get_args

import msgspec
import plugin_config_models as schema
from port_errors import Unsupported
from service_settings import _grant, management_scope
from worker_storage import publish_new_config as _publish_new

SCHEMA_SHA256 = "184afbbf3aaa81d6888b0ed4c3967c903242aa93cab604849fa3b785b1808579"
MODELS = {t.__name__: t for t in get_args(schema.GSC)}
MODELS.update(
    {
        k: getattr(schema, k)
        for k in (
            "GSC",
            "GSCData",
            "GsConfig",
            "ButtonState",
            "ButtonStatusField",
            "ButtonStateView",
            "button_state_view",
        )
    }
)
_RAW = dict[str, schema.GSC]


def _writable():
    grant = _grant.get()
    return bool(grant and grant.writable)


def _check_write():
    if not _writable():
        raise Unsupported(
            "configuration mutation requires plugin management permissions"
        )


def _diagnostic(level, event):
    # Configuration models can contain secrets. Keep only the native severity
    # and the kind of operation, never the key, file, failed value or exception.
    module = sys.modules.get("gsuid_core.logger")
    logger = getattr(module, "logger", None)
    if logger is not None:
        getattr(logger, level)(event)


def reconcile_config(stored, default, *, config_name=""):
    output = {}
    for key, prototype in default.items():
        value = stored.get(key)
        if type(prototype) is not type(value):
            if key in stored:
                _diagnostic("warning", "configuration type mismatch")
            output[key] = deepcopy(prototype)
            continue
        value.title, value.desc = prototype.title, prototype.desc
        if hasattr(prototype, "secret"):
            value.secret = prototype.secret
        if isinstance(
            value, (schema.GsIntConfig, schema.GsStrConfig, schema.GsListStrConfig)
        ):
            value.options = deepcopy(prototype.options)
        if isinstance(value, schema.GsButtonConfig):
            for attr in (
                "endpoint",
                "label",
                "level",
                "confirm",
                "status_fields",
                "show_progress",
                "poll_ms",
            ):
                setattr(value, attr, deepcopy(getattr(prototype, attr)))
        if isinstance(value, schema.GsRepeatGroupConfig):
            value.template = deepcopy(prototype.template)
            value.data = [
                reconcile_config(row, prototype.template, config_name=config_name)
                for row in value.data
            ]
        output[key] = value
    output.update((k, v) for k, v in stored.items() if k not in default)
    return output


def _group(raw, template):
    group = deepcopy(template)
    for key, item in group.items():
        if isinstance(item, schema.GsRepeatGroupConfig):
            values = raw.get(key)
            item.data = (
                [_group(v, item.template) for v in values if isinstance(v, dict)]
                if isinstance(values, list)
                else []
            )
        elif key in raw and not isinstance(item, schema.GsDivider):
            item.data = raw[key]
    return group


def _repair(saved, defaults):
    _diagnostic("warning", "repair configuration schema")
    fixed = {}
    for key, value in saved.items():
        replacement = defaults.get(key)
        try:
            typed = msgspec.json.decode(msgspec.json.encode(value), type=schema.GSC)
            if replacement is not None and list(value) != list(
                msgspec.to_builtins(replacement)
            ):
                typed = deepcopy(replacement)
        except msgspec.ValidationError:
            if replacement is None:
                _diagnostic("warning", "removed invalid configuration entry")
                continue
            typed = deepcopy(replacement)
        fixed[key] = typed
    return fixed


def _assign(item, value):
    if isinstance(item, schema.GsRepeatGroupConfig) and isinstance(value, list):
        item.data = [
            _group(row, item.template) for row in value if isinstance(row, dict)
        ]
    elif type(item.data) is type(value):
        item.data = value
    elif isinstance(item, schema.GsTimeRConfig) and isinstance(value, list):
        item.data = tuple(value)
    elif (
        isinstance(item, schema.GsTimeRangeConfig)
        and isinstance(value, (list, tuple))
        and len(value) == 2
    ):
        try:
            start, end = value
            item.data = ((int(start[0]), int(start[1])), (int(end[0]), int(end[1])))
        except (TypeError, IndexError, ValueError):
            return False
    elif isinstance(item, schema.GsFloatConfig) and isinstance(value, int) and not isinstance(value, bool):
        item.data = float(value)
    elif isinstance(item, schema.GsDateConfig) and isinstance(value, str):
        try:
            item.data = date.fromisoformat(value)
        except ValueError:
            return False
    else:
        return False
    return True


def _configuration_path(root, value, *, directory=False):
    """Keep relative settings together across disposable worker directories."""
    path = Path(value)
    base = root
    if not path.is_absolute():
        windows = PureWindowsPath(value)
        if windows.anchor or ".." in windows.parts or ":" in str(value):
            raise ValueError("configuration path must stay in its private directory")
        cwd = Path.cwd().resolve()
        base = cwd if cwd.is_relative_to(root) else root / "relative-config"
        path = base / path
    if path.drive.startswith("\\\\"):
        raise ValueError("configuration path must be local")
    resolved = path.resolve()
    if (
        not resolved.is_relative_to(base)
        or not resolved.is_relative_to(root)
        or (not directory and resolved == base)
    ):
        raise ValueError("configuration path outside plugin data")
    return resolved


def _private_config_file(root, value):
    path = _configuration_path(root, value)
    if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError("configuration path must be a private file")
    return path


def configuration_type(root, plugin=None, *, registry=None, lifetime=None):
    root = Path(root).resolve()
    instances = {} if registry is None else registry
    lock = RLock()

    def check_active():
        if lifetime is not None:
            lifetime()

    def checked(path):
        check_active()
        return _private_config_file(root, path)

    def persist(path, values):
        _check_write()
        path = checked(path)
        if path.parent == root / "relative-config":
            path.parent.mkdir(exist_ok=True)
        content = msgspec.json.format(msgspec.json.encode(values), indent=4)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
            pending = Path(file.name)
        try:
            pending.write_bytes(content)
            # Native writes withstand short-lived file locks. Retry only
            # transient publication failures, and recheck authority each time.
            for attempt in range(5):
                _check_write()
                if checked(path) != path:
                    raise ValueError("configuration destination changed")
                try:
                    os.replace(pending, path)
                    break
                except OSError as exc:
                    busy = exc.errno in (errno.EBUSY, errno.EAGAIN, errno.EINTR)
                    if attempt == 4 or not (busy or getattr(exc, "winerror", None) in (32, 33)):
                        raise
                    time.sleep(0.25 * (attempt + 1))
        finally:
            pending.unlink(missing_ok=True)

    def migrate_file(old, final):
        _check_write()
        final.parent.mkdir(exist_ok=True, parents=True)
        try:
            content = old.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return
        with tempfile.NamedTemporaryFile(dir=final.parent, delete=False) as file:
            pending = Path(file.name)
        try:
            pending.write_text(content, encoding="utf-8")
            if _publish_new(pending, final):
                old.unlink()
        finally:
            pending.unlink(missing_ok=True)

    class StringConfig:
        _check_active = staticmethod(check_active)

        def __new__(cls, config_name, CONFIG_PATH, config_list):
            if config_name is None:
                raise ValueError("Config.name is None!")
            with lock:
                if _writable() and config_name in instances:
                    existing = instances[config_name]
                    if getattr(existing, "_sdk_owner", None) is not None:
                        raise ValueError("configuration name already attached to an SDK plugin")
                    return existing
                return super().__new__(cls)

        def __init__(self, config_name, CONFIG_PATH, config_list):
            with lock:
                paths = CONFIG_PATH if isinstance(CONFIG_PATH, list) else [CONFIG_PATH]
                *previous, final = map(checked, paths)
                if not final.exists():
                    for old in previous:
                        if old.is_file():
                            migrate_file(old, final)
                            break
                # A same-name registration reuses the published instance.
                # A failed load must not redirect its subsequent writes.
                previous_state = vars(self).copy()
                try:
                    self.CONFIG_PATH = final
                    self.config_name = config_name
                    self.plugin_name = plugin
                    self._defaults = deepcopy(config_list)
                    self.update_config()
                except BaseException:
                    vars(self).clear()
                    vars(self).update(previous_state)
                    raise
                if _writable():
                    instances[config_name] = self

        @property
        def config_list(self):
            self._check_active()
            return self._defaults if _writable() else deepcopy(self._defaults)

        config_default = config_list

        @property
        def config(self):
            self._check_active()
            return self._values if _writable() else deepcopy(self._values)

        def _read(self):
            path = checked(self.CONFIG_PATH)
            if not path.exists():
                return {}
            try:
                text = path.read_text("utf-8")
            except UnicodeDecodeError:
                text = path.read_text()
            try:
                return msgspec.json.decode(text, type=_RAW)
            except msgspec.ValidationError:
                return _repair(msgspec.json.decode(text), self._defaults)

        def update_config(self):
            with lock:
                values = reconcile_config(
                    self._read(), self._defaults, config_name=self.config_name
                )
                if _writable():
                    persist(self.CONFIG_PATH, values)
                self._values = values

        def repair_config(self):
            _check_write()
            with lock:
                raw = msgspec.json.decode(checked(self.CONFIG_PATH).read_bytes())
                persist(self.CONFIG_PATH, _repair(raw, self._defaults))

        def _ordered_values(self, *, exclude=()):
            selected = {k: v for k, v in self._values.items() if k not in exclude}
            return {k: selected[k] for k in self._defaults if k in selected} | selected

        def sort_config(self):
            _check_write()
            with lock:
                values = self._ordered_values()
                persist(self.CONFIG_PATH, values)
                self._values = values

        def write_config(self):
            with lock:
                persist(self.CONFIG_PATH, self._values)

        def __iter__(self):
            self._check_active()
            return iter(self._values)

        def __len__(self):
            self._check_active()
            return len(self._values)

        def __getitem__(self, key):
            self._check_active()
            item = self._values[key]
            return item if _writable() else deepcopy(item)

        def get_raw_config(self):
            self._check_active()
            return msgspec.to_builtins(self._values)

        def get_config(self, key, default_value=None):
            check_active()
            if key not in self._values and key in self._defaults:
                _diagnostic("info", "reload missing configuration entry")
                self.update_config()
            if key in self._values:
                return self[key]
            _diagnostic("warning", "unknown configuration entry")
            for kind, cls in (
                (str, schema.GsStrConfig),
                (bool, schema.GsBoolConfig),
                (list, schema.GsListStrConfig),
                (dict, schema.GsDictConfig),
            ):
                if isinstance(default_value, kind):
                    break
            else:
                cls, default_value = schema.GsBoolConfig, False
            return cls("缺省值", "获取错误的配置项", default_value)

        def set_config(self, key, value):
            check_active()
            _check_write()
            with lock:
                if key not in self._defaults:
                    return False
                item = self._values[key]
                if isinstance(item, schema.GsButtonConfig):
                    return True
                updated = deepcopy(item)
                if not _assign(updated, value):
                    _diagnostic("warning", "invalid configuration value")
                    return False
                self._write_value(key, updated.data)
                return True

        def _write_value(self, key, value):
            item = self._values[key]
            previous, item.data = item.data, value
            try:
                self.write_config()
            except BaseException:
                item.data = previous
                raise

        def set_button_state(self, key, state):
            check_active()
            _check_write()
            with lock:
                if not isinstance(self._values.get(key), schema.GsButtonConfig):
                    return False
                self._write_value(key, state)
                return True

        def migrate_from(self, old_configs):
            check_active()
            _check_write()
            old_configs = (
                old_configs if isinstance(old_configs, list) else [old_configs]
            )
            with lock:
                for old in old_configs:
                    if (
                        not isinstance(old, StringConfig)
                        or old.CONFIG_PATH == self.CONFIG_PATH
                    ):
                        raise ValueError(
                            "expected another configuration in the same profile"
                        )
                    moved = self._defaults.keys() & old._values.keys()
                    if not moved:
                        continue
                    # Plugins can retain an entry returned by get_config at import.
                    # Stage the write without mutating those objects until publication.
                    values = self._ordered_values()
                    pending = values.copy()
                    for key in moved:
                        pending[key] = copy(values[key])
                        pending[key].data = old._values[key].data
                    persist(self.CONFIG_PATH, pending)
                    for key in moved:
                        values[key].data = pending[key].data
                    self._values = values
                    # A failed source cleanup can now be retried.
                    remaining = old._ordered_values(exclude=moved)
                    persist(old.CONFIG_PATH, remaining)
                    old._values = remaining

    return StringConfig


def configuration_manager_type(root, string_config, *, lifetime=None):
    root = Path(root).resolve()
    lock = RLock()

    def check_active():
        if lifetime is not None:
            lifetime()

    class ConfigSetManager:
        def __init__(self, base_path, config_template, name_suffix=""):
            check_active()
            self._base_path = _configuration_path(root, base_path, directory=True)
            self._config_template = config_template
            self._name_suffix = name_suffix
            self._cache = {}

        def _get_config_path(self, config_name):
            return self._base_path / f"{config_name}.json"

        def _file(self, name):
            check_active()
            if (
                not name
                or name in {".", ".."}
                or any(char in name for char in "/\\:\0")
                or (os.name == "nt" and PureWindowsPath(f"{name}.json").is_reserved())
            ):
                raise ValueError("configuration name must be a single path component")
            base = self._base_path.resolve()
            path = _configuration_path(root, self._get_config_path(name))
            if (
                base != self._base_path
                or not base.is_relative_to(root)
                or path == base
                or not path.is_relative_to(base)
            ):
                raise ValueError("configuration outside managed directory")
            if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
                raise ValueError("configuration path must be a private file")
            return path

        def _list_configs(self):
            base = self._base_path.resolve()
            if base != self._base_path or not base.is_relative_to(root):
                raise ValueError("configuration set outside private profile")
            if not base.exists():
                return []
            return sorted(
                path.stem
                for path in base.iterdir()
                if path.suffix == ".json"
                and path.is_file()
                and self._file(path.stem).is_file()
            )

        def _create_string_config(self, config_name):
            path = self._file(config_name)
            if _writable():
                path.parent.mkdir(parents=True, exist_ok=True)
            return string_config(
                f"{type(self).__name__}{self._name_suffix}_{config_name}",
                path,
                self._config_template.copy(),
            )

        def get_config(self, config_name):
            with lock:
                self._file(config_name)
                if config_name in self._cache:
                    return self._cache[config_name]
                item = self._create_string_config(config_name)
                if _writable():
                    self._cache[config_name] = item
                return item

        def list_available(self):
            check_active()
            return self._list_configs()

        def get_all_configs(self):
            return {name: self.get_config(name) for name in self.list_available()}

        def get_config_dict(self, config_name):
            config = self.get_config(config_name)
            return {key: config.get_config(key).data for key in self._config_template}

        def exists(self, config_name):
            return self._file(config_name).is_file()

        def copy(self, source_name, new_name):
            check_active()
            _check_write()
            source_name = (source_name or "").strip()
            new_name = (new_name or "").strip()
            if not new_name:
                return "名称不能为空"
            if "+" in new_name:
                return "配置文件名称不允许包含 '+' 字符"
            if not source_name or source_name == new_name:
                return "新名称与原配置相同"
            with lock:
                source = self._file(source_name)
                if not source.is_file():
                    return f"配置文件 '{source_name}' 不存在"
                dest = self._file(new_name)
                if dest.exists():
                    return f"配置文件 '{new_name}' 已存在"
                dest.parent.mkdir(parents=True, exist_ok=True)
                pending = None
                try:
                    with (
                        source.open("rb") as incoming,
                        tempfile.NamedTemporaryFile(
                            dir=dest.parent, delete=False
                        ) as outgoing,
                    ):
                        pending = Path(outgoing.name)
                        shutil.copyfileobj(incoming, outgoing)
                    if not _publish_new(pending, dest):
                        return f"配置文件 '{new_name}' 已存在"
                finally:
                    if pending is not None:
                        pending.unlink(missing_ok=True)
                self._cache.pop(new_name, None)
            return None

        def create_default(self, config_name):
            _check_write()
            with lock:
                if config_name in self.list_available():
                    return False
                self.get_config(config_name)
                return True

        def delete(self, config_name):
            _check_write()
            with lock:
                path = self._file(config_name)
                try:
                    path.unlink()
                except OSError:
                    return False
                self._cache.pop(config_name, None)
                return True

        def drop_cache(self, config_name):
            check_active()
            _check_write()
            with lock:
                self._cache.pop(config_name, None)

        def clear_cache(self):
            check_active()
            _check_write()
            with lock:
                self._cache.clear()

    return ConfigSetManager


def install_settings(package, data_root, plugin):
    raw = pkgutil.get_data(__name__, "plugin_config_models.py")
    if (
        raw is None
        or hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest() != SCHEMA_SHA256
    ):
        raise RuntimeError("fixed GsCore configuration schema checksum mismatch")
    namespace = package("gsuid_core.utils.plugins_config", Path(__file__).parent / "plugin_setting_templates")
    models = package("gsuid_core.utils.plugins_config.models")
    vars(models).update(MODELS)
    module = package("gsuid_core.utils.plugins_config.gs_config")
    for name in (
        "GSC", "GSCData", "GsDivider", "ButtonState", "GsIntConfig", "GsStrConfig",
        "GsBoolConfig", "GsDateConfig", "GsDictConfig", "GsColorConfig", "GsFloatConfig",
        "GsTimeRConfig", "GsButtonConfig", "GsListStrConfig", "GsTimeRangeConfig",
        "GsRepeatGroupConfig",
    ):
        setattr(module, name, MODELS[name])
    registry = {}
    generation = sys.modules["gsuid_core.app_life"]

    def check_generation():
        if generation.retired or sys.modules.get(module.__name__) is not module:
            raise Unsupported("configuration generation has retired")

    def check_actions():
        check_generation()
        _check_write()

    def replace_sdk_config(name, previous, current):
        check_actions()
        if registry.get(name) is not previous:
            raise Unsupported("configuration registration changed")
        if current is None:
            registry.pop(name, None)
            return
        registry[name] = current

        # Teardown no longer has management authority. This closure can
        # revoke only the entry created here, never a replacement.
        def release():
            if registry.get(name) is current:
                del registry[name]

        return release

    module._replace_sdk_config = replace_sdk_config
    module._check_actions = check_actions
    module.StringConfig = configuration_type(data_root, plugin, registry=registry, lifetime=check_generation)
    module.ConfigSetManager = configuration_manager_type(data_root, module.StringConfig, lifetime=check_generation)
    module.all_config_list = MappingProxyType(registry)
    module.reconcile_config = reconcile_config
    install_builtin_configs(namespace, module, check_generation)
    sys.modules.pop(namespace.__name__ + ".button_action", None)
    namespace.button_action = import_module(namespace.__name__ + ".button_action")


def install_builtin_configs(namespace, module, check_generation):
    # Declarative schemas from GsCore, distributed under GPL-3.0.
    # File operations stay in this profile's translated RES and CONFIGS_PATH.
    from gsuid_core.data_store import CONFIGS_PATH, RES

    module.CONFIGS_PATH, module.RES = CONFIGS_PATH, RES
    definitions = (
        ("core_plugins_config", "GsCore", "config_default", "CONIFG_DEFAULT", "core_config"),
        ("pic_upload_config", "GsCore图片上传", "pic_server_config", "PIC_UPLOAD_CONIFG", "pic_upload_config"),
        ("send_pic_config", "GsCore发送图片", "send_pic_config", "SEND_PIC_CONIFG", "send_pic_config"),
        ("log_config", "GsCore日志配置", "log_config", "LOG_CONFIG", "log_config"),
        ("pic_gen_config", "GsCore图片生成", "pic_gen_config", "PIC_GEN_CONIFG", "pic_gen_config"),
        ("sp_config", "GsCore杂项配置", "sp_config", "SP_CONIFG", "sp_config"),
        ("database_config", "GsCore数据库配置", "database_config", "DATABASE_CONIFG", "database_config"),
        ("message_cache_config", "GsCore消息缓存", "message_cache_config", "MESSAGE_CACHE_CONIFG", "message_cache_config"),
        ("status_config", "GsCore状态配置", "status_config", "STATUS_CONIFG", "status_config"),
        ("backup_config", "GsCore备份配置", "backup_config", "BACKUP_CONFIG", "backup_config"),
        ("bm_config", "GsCore按钮和MD配置", "buttons_and_markdown_config", "BM_CONIFG_DEFAULT", "bm_config"),
        ("dashboard_config", "GsCore数据看板配置", "dashboard_config", "DASHBOARD_CONFIG", "dashboard_config"),
    )
    with management_scope(writable=True):
        for attr, title, source, export, filename in definitions:
            name = f"{namespace.__name__}.{source}"
            # Status defaults are evaluated against this generation's data root.
            sys.modules.pop(name, None)
            template = getattr(import_module(name), export)
            setattr(module, export, template)
            final = CONFIGS_PATH / (filename + ".json")
            paths = final if attr in {"bm_config", "dashboard_config"} else [RES / final.name, final]
            config = module.StringConfig(title, paths, template)
            config.plugin_name = None
            setattr(module, attr, config)
        module.pic_upload_config.migrate_from(module.core_plugins_config)
        module.bm_config.migrate_from([module.core_plugins_config, module.sp_config])
        module.sp_config.migrate_from(module.core_plugins_config)
        _install_pass_config(namespace, module, check_generation)


def _install_pass_config(namespace, module, check_generation):
    """Resolve the provider on every access, without creating a legacy file on import."""
    name = namespace.__name__ + ".pass_config"
    sys.modules.pop(name, None)
    template = import_module(name).PASS_CONIFG_DEFAULT
    path = module.CONFIGS_PATH / "pass_config.json"
    module._legacy_pass_config = None
    lock = RLock()
    preview = None

    def legacy():
        nonlocal preview
        with lock:
            check_generation()
            if module._legacy_pass_config is not None:
                return module._legacy_pass_config
            # Reading a previously unused setting does not confer management
            # rights. Re-read from disk before publishing a writable instance.
            if not _writable() and preview is not None:
                return preview
            obj = module.StringConfig("GsCore验证配置", path, template)
            obj.plugin_name = None
            if _writable():
                obj.migrate_from(module.core_plugins_config)
                module._legacy_pass_config = obj
                preview = None
            else:
                preview = obj
            return obj

    def resolve(attr):
        if attr != "pass_config":
            raise AttributeError(f"module {module.__name__!r} has no attribute {attr!r}")
        check_generation()
        if "gsuid_core.meta_plugins" not in sys.modules:
            return legacy()
        from gsuid_core.utils._mihoyo_compat import resolve_mihoyo_symbol

        return resolve_mihoyo_symbol(
            module.__name__, attr, "core_mihoyo.api.pass_config", legacy
        )

    module._get_legacy_pass_config = legacy
    module.__getattr__ = resolve
    if path.is_file() or template.keys() & module.core_plugins_config.get_raw_config().keys():
        legacy()
