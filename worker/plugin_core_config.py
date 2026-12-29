"""Public framework configuration scoped to a single worker profile."""

from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
from threading import RLock
from typing import Any, Callable, Literal, Sequence, Tuple, Union

from plugin_data_store import storage_lifetime
from port_errors import Unsupported
from service_settings import _grant

# Non-secret defaults in gsuid_core/config.py at 88a124ae. The worker
# never discovers a gateway, copies host secrets, or provisions operator IDs.
DEFAULTS = {
    "HOST": "localhost",
    "PORT": "8765",
    "LANGUAGE": "zh-cn",
    "masters": [],
    "superusers": [],
    "framework_aliases": ["GsCore", "gsuid_core"],
    "misfire_grace_time": 90,
    "enable_empty_start": True,
    "command_start": [],
    "log": {"level": "INFO", "output": ["stdout", "stderr", "file"], "module": False},
    "sv": {},
    "ENABLE_HTTP": False,
    # In-process worker ASGI has its own empty allowlist. No host policy is read.
    "web_cors_origins": [],
}
WRITABLE = {"LANGUAGE", "log", "command_start", "enable_empty_start", "framework_aliases", "misfire_grace_time"}
PROTECTED = {
    "REGISTER_CODE",
    "WS_TOKEN",
    "TRUSTED_IPS",
    "web_max_sessions",
}


@dataclass(frozen=True)
class SelectOption:
    default: Any
    choices: Sequence = ()
    provider: Callable | None = None
    multi: bool = False

    def resolve(self):
        values = self.provider() if self.provider else self.choices
        pairs = [(v, v) if isinstance(v, str) else v for v in values]
        return {"type": "multiselect" if self.multi else "strictselect",
                "options": [v for v, _ in pairs], "labels": dict(pairs)}


def _language_choices():
    from gsuid_core.i18n import available_language_codes, lang_display_name

    return [(code, lang_display_name(code)) for code in available_language_codes()]


def _validate(key, value):
    if key == "LANGUAGE":
        if not isinstance(value, str) or len(value) > 64:
            raise ValueError("invalid profile language")
    elif key in ("command_start", "framework_aliases"):
        if not isinstance(value, list) or not all(isinstance(prefix, str) for prefix in value):
            raise ValueError(f"{key} must be a list of strings")
    elif key == "enable_empty_start":
        if type(value) is not bool:
            raise ValueError("enable_empty_start must be a boolean")
    elif key == "log":
        if (
            not isinstance(value, dict)
            or set(value) - {"level", "output", "module"}
            or value.get("level", "INFO")
            not in {
                "TRACE",
                "DEBUG",
                "INFO",
                "SUCCESS",
                "WARNING",
                "ERROR",
                "CRITICAL",
            }
            or not isinstance(value.get("output", []), list)
            or any(
                sink not in ("stdout", "stderr", "file")
                for sink in value.get("output", [])
            )
            or type(value.get("module", False)) is not bool
        ):
            raise ValueError("invalid profile log settings")
    elif key == "misfire_grace_time":
        if value is not None and (type(value) is not int or value <= 0):
            raise ValueError("invalid task misfire grace period")
    return deepcopy(value)


class ProfileConfig:
    _file_lock = RLock()

    def __init__(self, root, plugin_store=None):
        self.lock = False
        self._plugin_store = plugin_store
        self._root = Path(root).resolve()
        self.values = deepcopy(DEFAULTS)
        self.pending = {}
        self.update_config()

    @property
    def path(self):
        return self._root / "resources" / "config.json"

    @property
    def config(self):
        self._check_active()
        return deepcopy(self.values)

    def _check_active(self):
        if self._plugin_store is not None:
            self._plugin_store._check_active()

    def _check_path(self, path):
        self._check_active()
        if (
            not path.is_relative_to(self._root)
            or path.resolve() != path
            or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1))
        ):
            raise Unsupported("framework configuration is outside private storage")

    def _read(self):
        self._check_path(self.path)
        values = deepcopy(DEFAULTS)
        if self.path.exists():
            if self.path.stat().st_size > 1024 * 1024:
                raise ValueError("profile configuration is too large")
            source = json.loads(self.path.read_bytes())
            if not isinstance(source, dict) or source.keys() - DEFAULTS.keys():
                raise Unsupported("unexpected fields in private framework configuration")
        else:
            # A previous Loader may have saved only its mutable settings in
            # SQLite. Read that database once, leaving it intact for rollback.
            legacy = self._root / "framework-config.sqlite3"
            self._check_path(legacy)
            source = {}
            if legacy.exists():
                with closing(sqlite3.connect(legacy.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                    source = {
                        key: json.loads(raw) for key, raw in db.execute("SELECT name,value FROM settings")
                        if key in WRITABLE
                    }
        for key in source.keys() & WRITABLE:
            value = _validate(key, source[key])
            if isinstance(values[key], dict):
                values[key].update(value)
            else:
                values[key] = value
        return values

    def _publish(self, values):
        data = json.dumps(values, indent=4, ensure_ascii=False, allow_nan=False).encode()
        if len(data) > 1024 * 1024:
            raise ValueError("profile configuration is too large")
        self._check_path(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        pending = None
        try:
            with NamedTemporaryFile(dir=self.path.parent, delete=False) as stream:
                pending = Path(stream.name)
                stream.write(data)
            self._check_path(self.path)
            os.replace(pending, self.path)
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)

    def update_config(self):
        with self._file_lock:
            values = self._read()
            if not self.path.exists():
                self._publish(values)
            self.pending.clear()
            self.values = values

    def get_config(self, key):
        self._check_active()
        if key in PROTECTED:
            raise Unsupported("host configuration is unavailable")
        return deepcopy(self.values.get(key, {}))

    def _can_update(self, key):
        self._check_active()
        if key not in DEFAULTS and key not in PROTECTED:
            return False
        grant = _grant.get()
        if key not in WRITABLE or not grant or not grant.writable:
            raise Unsupported("framework setting requires a private management grant")
        if self._plugin_store is not None:
            self._plugin_store._authorize()
        return True

    def lazy_set_config(self, key, value):
        if self._can_update(key):
            self.values[key] = _validate(key, value)
            self.pending[key] = deepcopy(value)

    def write_config(self):
        self._check_active()
        if not self.pending:
            return
        with self._file_lock:
            values = self._read()
            for key, value in self.pending.items():
                if not self._can_update(key):
                    raise Unsupported("unrecognized framework setting")
                values[key] = _validate(key, value)
            self._publish(values)
            self.pending.clear()

    def lazy_write_config(self):
        self.write_config()
        if self._plugin_store is not None:
            self._plugin_store.save_dirty()

    def set_config(self, key, value):
        if not self._can_update(key):
            return False
        previous_value = self.values[key]
        previous_pending = dict(self.pending)
        self.lazy_set_config(key, value)
        try:
            self.write_config()
        except Exception:
            self.values[key] = previous_value
            self.pending = previous_pending
            raise
        return True


def install_core_config(module, data_root, plugin_store=None):
    check_generation = storage_lifetime()
    module.OLD_CONFIG_PATH = Path(__file__).parent / "registry_api" / "config.json"
    module.CONFIG_PATH = Path(data_root).resolve() / "resources" / "config.json"
    # Type declarations describe the native keys. Reading or writing a protected
    # setting still goes through ProfileConfig's permission checks.
    module.Choice = Union[str, Tuple[str, str]]
    module.STR_CONFIG = Literal["HOST", "PORT", "WS_TOKEN", "REGISTER_CODE", "LANGUAGE"]
    module.INT_CONFIG = Literal["misfire_grace_time", "web_max_sessions"]
    module.LIST_CONFIG = Literal[
        "superusers", "masters", "command_start", "TRUSTED_IPS",
        "framework_aliases", "web_cors_origins",
    ]
    module.DICT_CONFIG = Literal["sv", "log"]
    module.BOOL_CONFIG = Literal["enable_empty_start", "ENABLE_HTTP"]
    module.CONFIG_DEFAULT = deepcopy(DEFAULTS)
    module.SelectOption = SelectOption
    module.CORE_CONFIG = deepcopy(DEFAULTS)
    options = module.CONFIG_OPTIONS = {
        "LANGUAGE": SelectOption("zh-cn", provider=_language_choices),
        "log_level": SelectOption("INFO", ["TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]),
        "log_output": SelectOption(["stdout", "stderr", "file"], ["stdout", "stderr", "file"], multi=True),
    }
    module.CORE_CONFIG["LANGUAGE"] = options["LANGUAGE"]
    module.CORE_CONFIG["log"].update(level=options["log_level"], output=options["log_output"])
    module.plugins_sample = dict(name="", pm=6, priority=5, enabled=True, area="SV", black_list=[],
                                 white_list=[], bot_white_list=[], bot_black_list=[], prefix=[],
                                 force_prefix=[], disable_force_prefix=False, allow_empty_prefix=False,
                                 runtime_mode="in_process", worker_max_memory_mb=0, worker_auto_restart=True,
                                 worker_concurrency=16, sv={})

    class CoreConfig(ProfileConfig):
        def __init__(self):
            super().__init__(data_root, plugin_store)

        def _check_active(self):
            check_generation()
            super()._check_active()

    CoreConfig.__module__, CoreConfig.__qualname__ = module.__name__, "CoreConfig"
    module.CoreConfig = CoreConfig
    module.core_config = CoreConfig()
    if plugin_store is not None:
        plugin_store.publish(module)
    return module.core_config
