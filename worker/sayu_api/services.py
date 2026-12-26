"""Service declarations, scoped registration and the public trigger index."""

import inspect
import sys
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps

import plugin_trigger
from plugin_messages import Event
from plugin_service_store import ROUTING_FIELDS
from port_errors import IssuerUnavailable, Unsupported
from target_transport import UnsupportedMessage

_routes = []
_dispatched_callback = ContextVar("dispatched_callback", default=None)
_account_routes = []
_plugin_settings = {}
_services = {}
_service_store = None
_prefix = ""
_plugin = ""
_IMPLICIT_PREFIX = object()


def reset_services(plugin, prefix):
    global _routes, _plugin_settings, _services, _plugin, _prefix, _service_store
    # A plugin may retain SL or a decorator across a generation boundary.
    # Never refill the previous generation's mappings with the new services.
    _routes, _plugin_settings, _services = [], {}, {}
    plugin_trigger.bump_registry_version()
    _account_routes.clear()
    _plugin, _prefix = plugin, prefix
    _service_store = None


def current_plugin_settings():
    return _plugin_settings.get(_service_store.name if _service_store else _plugin)


@contextmanager
def registration_scope():
    previous = _routes.copy()
    try:
        yield
    except BaseException:
        # A decorator can replace a route in another module's existing SV.
        # Restore the lookup table together with the active route list.
        old = {(r.sv, r.type, r.head): r for r in previous}
        for route in _routes:
            table = route.sv.TL[route.type]
            prior = old.get((route.sv, route.type, route.head))
            if prior is not None:
                table[route.head] = prior
            elif table.get(route.head) is route:
                del table[route.head]
                if not table:
                    del route.sv.TL[route.type]
        _routes[:] = previous
        plugin_trigger.bump_registry_version()
        raise


@contextmanager
def private_service_registration(plugin):
    """Collect a built-in's native decorators under its own package settings."""
    global _routes, _plugin_settings, _plugin, _service_store
    original = _routes, _plugin_settings, _plugin, _service_store
    _routes, _plugin_settings, _plugin, _service_store = [], {}, plugin, None
    try:
        yield
        _account_routes[:] = [
            route for route in _account_routes if route.sv.self_plugin_name != plugin
        ]
        _account_routes.extend(_routes)
    finally:
        _routes, _plugin_settings, _plugin, _service_store = original


def active_account_routes():
    if not _account_routes:
        return _account_routes

    from gsuid_core.utils._mihoyo_compat import get_core_mihoyo_api

    if get_core_mihoyo_api() is None:
        return _account_routes
    # Keep the built-in account card. Only login routes are deactivated.
    return [
        r
        for r in _account_routes
        if not r.func.__module__.endswith(".core_command.user_login")
    ]


def registration_counts():
    """Counts of distinct services and handlers, including multiple aliases per handler."""
    routes = [*_routes, *active_account_routes()]
    return {
        "services": len({id(route.sv) for route in routes}),
        "handlers": len({inspect.unwrap(route.func) for route in routes}),
        "triggers": len(routes),
    }


def registered_triggers():
    """List registrations without invoking plugin code or inspecting any user data."""
    return [
        {
            "service": route.sv.name,
            "handler": route.func.__module__ + "." + route.func.__qualname__,
            "mode": route.type,
            "pattern": route.keyword,
            "prefix": bool(route.prefix),
            "area": route.sv.area,
        }
        for route in (*_routes, *active_account_routes())
    ]


def check_redeclaration(instance, options):
    for key, declared in instance._restrictions.items():
        if key in options:
            value = tuple(options[key]) if key.endswith("_list") else options[key]
            if value != declared:
                raise Unsupported("conflicting permission declarations for one name")


def modify_func(func):
    """Wrap one registered callback and retire its invocation-local waiters."""
    generation = sys.modules.get("gsuid_core.app_life")

    @wraps(func)
    async def wrapper(bot, event):
        if generation is not None:
            _active_services(generation)
        try:
            return await func(bot, event)
        except (
            UnsupportedMessage,
            Unsupported,
            IssuerUnavailable,
            NotImplementedError,
        ):
            raise
        except Exception as error:
            from gsuid_core.logger import logger

            logger.error("service callback failed")
            logger.exception(error)
            # The dispatcher must distinguish a failed call from a successful
            # command without output. Direct callers observe the native None.
            if _dispatched_callback.get() is wrapper:
                raise
        finally:
            bot.release_waiters()

    return wrapper


def _public_triggers(public_routes, registry, *, meta_only=False):
    # Never expose the separately authorized account handlers in this index.
    active = set(public_routes)
    # Package services are owned by SL.lst. A plugin can remove one and
    # invalidate the index. Declaration-only profiles have no public registry.
    services = (
        registry.values()
        if registry is not None
        else dict.fromkeys(r.sv for r in public_routes)
    )
    for service in services:
        buckets = (service.TL.get("meta", {}),) if meta_only else service.TL.values()
        for bucket in buckets:
            for route in bucket.values():
                if route in active and route.sv is service:
                    yield route


class SVList:
    def __init__(self):
        self.lst = {}
        self.plugins = {}
        self.detail_lst = {}

    @property
    def get_lst(self):
        return self.lst


def _active_services(generation):
    if sys.modules.get("gsuid_core.app_life") is not generation or generation.retired:
        raise Unsupported("service registry belongs to a stopped generation")


def _service_class(cls, base):
    # Worker-internal constructors and plugin imports must yield the same
    # public type. A saved constructor belongs to its original registry.
    if cls is base:
        cls = getattr(sys.modules["gsuid_core.sv"], base.__name__)
    _active_services(cls._service_generation)
    return cls


def _trigger_method(mode):
    """The six text decorators share a native call signature."""
    def register(self, keyword, block=False, to_me=False, prefix=True, to_ai="", covers=None, aliases=None,
                 aside=None, timeout=60.0, background=False, background_grace=5.0):
        return self._on(mode, keyword, block, to_me, prefix, to_ai, covers, aliases,
                        aside, timeout, background, background_grace)

    register.__name__ = "on_" + mode
    register.__qualname__ = "SV." + register.__name__
    return register


class SV:
    is_initialized = False
    aside = None

    def __new__(cls, name=None, *args, **kwargs):
        if name is None:
            raise ValueError("SV.name is None!")
        cls = _service_class(cls, SV)
        if _service_store is not None and name in _services:
            positional = dict(
                zip(
                    (
                        "pm",
                        "priority",
                        "enabled",
                        "area",
                        "black_list",
                        "white_list",
                        "aside",
                    ),
                    args,
                )
            )
            existing = _services[name]
            if existing.is_initialized:
                check_redeclaration(existing, {**positional, **kwargs})
            if kwargs.get("aside") is not None:
                existing.aside = kwargs["aside"]
            return existing
        # Some extensions use SV.__new__ and populate the fields directly.
        # Reserve the identity and bind its generation before any decorators run.
        service = super().__new__(cls)
        service.name = name
        service._generation = cls._service_generation
        service._registry = _routes
        service.TL = {}
        if _service_store is not None:
            _services[name] = service
        return service

    def __init__(
        self,
        name="",
        pm=6,
        priority=5,
        enabled=True,
        area="ALL",
        black_list=(),
        white_list=(),
        aside=None,
    ):
        if self.is_initialized:
            if aside is not None:
                self.aside = aside
            return
        self.pm = pm
        self.priority = priority
        self.area = area
        self.enabled = enabled
        self.aside = aside
        self.white_list, self.black_list = list(white_list), list(black_list)
        self._bind_declaration()

    def _bind_declaration(self):
        _active_services(self._generation)
        if self._registry is not _routes or (
            _service_store is not None and _services.get(self.name) is not self
        ):
            raise Unsupported("service declaration outside its original scope")
        self.self_plugin_name = _service_store.name if _service_store else _plugin
        self._restrictions = {
            "pm": self.pm,
            "area": self.area,
            "black_list": tuple(self.black_list),
            "white_list": tuple(self.white_list),
        }
        self._acl_blocked = bool(self.black_list or self.white_list)
        if _service_store is not None:
            _service_store.restore("service", self)
            owner = self.self_plugin_name
            if not hasattr(self, "plugins"):
                self.plugins = _plugin_settings.get(owner) or Plugins(
                    owner, allow_empty_prefix=_IMPLICIT_PREFIX
                )
            sys.modules["gsuid_core.sv"].SL.detail_lst.setdefault(
                self.plugins, []
            ).append(self)
        self.is_initialized = True

    def set(self, is_lazy=True, **changes):
        _active_services(self._generation)
        if _service_store is None or _services.get(self.name) is not self:
            raise Unsupported("service management requires the active package")
        _service_store.update("service", self, changes, is_lazy)

    def enable(self):
        self.set(enabled=True)

    def disable(self):
        self.set(enabled=False)

    def _on(
        self,
        type,
        keyword,
        block=False,
        to_me=False,
        prefix=True,
        to_ai="",
        covers=None,
        aliases=None,
        aside=None,
        timeout=60.0,
        background=False,
        background_grace=5.0,
        **options,
    ):
        mode, commands = type, keyword

        def decorate(handler):
            _active_services(self._generation)
            if self._registry is not _routes:
                raise Unsupported("service registration outside its original scope")
            if not self.is_initialized:
                self._bind_declaration()
            if options:
                raise Unsupported("unsupported trigger options")
            if not to_ai.strip() and (
                background or timeout != 60.0 or background_grace != 5.0
            ):
                from gsuid_core.logger import logger

                logger.warning("timeout and background options apply only to AI tools")
            if _service_store is None and (not self.enabled or self._acl_blocked):
                raise Unsupported("restricted service")
            words = (commands,) if isinstance(commands, str) else commands
            # Forced Plugins reconstruction affects new services. Existing
            # ones keep their original owner even when decorated later.
            settings = getattr(self, "plugins", None) or _plugin_settings.get(
                self.self_plugin_name
            )
            # Native decorators deduplicate with a set. Overlapping prefixes
            # can both match a regex, with insertion order breaking ties.
            prefixes = tuple(set(settings.prefixes)) if settings else (_prefix,)
            for word in words:
                if not isinstance(word, str):
                    raise ValueError("invalid trigger keyword")
                if word in self.TL:
                    continue
                prefixed = (
                    prefix and prefixes and mode not in {"message", "meta", "file"}
                )
                for literal_prefix in prefixes if prefixed else ("",):
                    route = plugin_trigger.Trigger(
                        mode,
                        word,
                        modify_func(handler),
                        literal_prefix,
                        block,
                        to_me,
                        aside,
                        self,
                    )
                    route.ai_description = to_ai
                    route.timeout = timeout
                    route.background = background
                    route.background_grace = background_grace
                    route.covers = covers
                    route.aliases = aliases
                    table = self.TL.setdefault(mode, {})
                    key = literal_prefix + word
                    if key in table:
                        _routes.remove(table[key])
                    table[key] = route
                    _routes.append(route)
                plugin_trigger.bump_registry_version()

            if to_ai.strip() and sys.modules["gsuid_core.ai_core"].local_tools:
                from gsuid_core.ai_core.trigger_bridge import _register_trigger_as_ai_tool

                _register_trigger_as_ai_tool(
                    func=handler, keyword=commands, to_ai_doc=to_ai.strip(), sv=self,
                    trigger_type=mode, covers=covers, aliases=aliases, timeout=timeout,
                    background=background, background_grace=background_grace,
                )

            @wraps(handler)
            async def decorated(bot, msg):
                _active_services(self._generation)
                return await handler(bot, msg)

            return decorated

        return decorate

    def register(self, mode, commands, *args, **options):
        return self._on(mode, commands, *args, **options)

    on_command = _trigger_method("command")
    on_fullmatch = _trigger_method("fullmatch")
    on_prefix = _trigger_method("prefix")
    on_suffix = _trigger_method("suffix")
    on_regex = _trigger_method("regex")
    on_keyword = _trigger_method("keyword")

    def on_file(self, file_type, block=False, to_me=False, prefix=True, to_ai="", covers=None, aliases=None,
                aside=None, timeout=60.0, background=False, background_grace=5.0):
        return self._on("file", file_type, block, to_me, prefix, to_ai, covers, aliases,
                        aside, timeout, background, background_grace)

    def on_message(self, unique_id=None, block=False, to_me=False, prefix=True, to_ai="", covers=None,
                   aliases=None, aside=None, timeout=60.0, background=False, background_grace=5.0):
        if unique_id is None:
            unique_id = str(uuid.uuid4())
        return self._on("message", unique_id, block, to_me, prefix, to_ai, covers, aliases,
                        aside, timeout, background, background_grace)

    def on_meta(self, event_name, block=False, aside=None):
        return self.register("meta", event_name, block=block, prefix=False, aside=aside)


class Plugins:
    def __hash__(self):
        return hash(f"{self.name}{self.priority}{self.pm}{self.area}")

    def __eq__(self, other):
        return isinstance(other, Plugins) and (self.name, self.pm, self.priority) == (
            other.name,
            other.pm,
            other.priority,
        )

    def __getattr__(self, key):
        if key in ROUTING_FIELDS:
            value = self._routing[key]
            return list(value) if isinstance(value, tuple) else value
        raise AttributeError(key)

    def __setattr__(self, key, value):
        if key in ROUTING_FIELDS and not self.__dict__.get("_unbound"):
            self.set(**{key: value})
        else:
            object.__setattr__(self, key, value)

    @property
    def prefixes(self):
        # The pinned decorator expands these fields once per registration.
        # A string assigned by Plugins.set remains a string until reload.
        values = deepcopy(self.prefix)
        if "" in values:
            values.remove("")
        if not self.disable_force_prefix:
            values.extend(self.force_prefix)
        if self.allow_empty_prefix:
            values.append("")
        return tuple(dict.fromkeys(values))

    def __new__(cls, name=None, *args, **kwargs):
        if name is None:
            raise ValueError("Plugins.name is None!")
        cls = _service_class(cls, Plugins)
        if _service_store is not None and name in _plugin_settings:
            current = _plugin_settings[name]
            if current._unbound:
                return super().__new__(cls) if kwargs.get("force") else current
            positional = dict(
                zip(
                    (
                        "pm",
                        "priority",
                        "enabled",
                        "area",
                        "black_list",
                        "white_list",
                        "bot_white_list",
                        "bot_black_list",
                    ),
                    args,
                )
            )
            check_redeclaration(current, {**positional, **kwargs})
            if kwargs.get("force"):
                return super().__new__(cls)
            return current
        return super().__new__(cls)

    def __init__(
        self,
        name="",
        pm=6,
        priority=5,
        enabled=True,
        area="SV",
        black_list=(),
        white_list=(),
        bot_white_list=(),
        bot_black_list=(),
        sv=None,
        prefix=(),
        force_prefix=(),
        disable_force_prefix=False,
        allow_empty_prefix=None,
        force=False,
        alias=(),
    ):
        if _service_store is None and name != _plugin:
            raise Unsupported("unsupported plugin configuration")
        # GsCore accepts additional entries in SL.plugins. Only the source
        # package owns an SV and its configuration. Other declarations are
        # mutable in-memory metadata, never a new store or authority.
        self._unbound = _service_store is not None and name != _service_store.name
        implicit = allow_empty_prefix is _IMPLICIT_PREFIX
        if implicit:
            allow_empty_prefix = False
        prefix = (prefix,) if isinstance(prefix, str) else tuple(prefix)
        force_prefix = tuple(force_prefix)
        routing = {
            "prefix": prefix,
            "force_prefix": force_prefix,
            "disable_force_prefix": disable_force_prefix,
            "allow_empty_prefix": (
                not any((*prefix, *force_prefix))
                if allow_empty_prefix is None
                else allow_empty_prefix
            ),
            "alias": tuple(alias),
        }
        if not self._unbound and getattr(self, "_initialized", False):
            if _service_store is not None and name == _service_store.name:
                _service_store.redeclare(self, routing, enabled, priority)
            return
        self._generation = sys.modules["gsuid_core.app_life"]
        self.name = name
        self.area = area
        self.pm = pm
        self.priority = priority
        self.enabled = enabled
        self._routing_defaults = routing
        self._routing = self._routing_defaults.copy()
        if self._unbound:
            for key, value in routing.items():
                setattr(self, key, list(value) if isinstance(value, tuple) else value)
        self.sv = {}
        self.white_list, self.black_list = list(white_list), list(black_list)
        self.bot_white_list, self.bot_black_list = (
            list(bot_white_list),
            list(bot_black_list),
        )
        self._restrictions = {
            "pm": pm,
            "area": area,
            "black_list": tuple(black_list),
            "white_list": tuple(white_list),
            "bot_white_list": tuple(bot_white_list),
            "bot_black_list": tuple(bot_black_list),
        }
        self._acl_blocked = bool(
            black_list or white_list or bot_black_list or bot_white_list
        )
        if _service_store is not None and name == _service_store.name:
            if force and name in _plugin_settings:
                # An omitted argument in a forced reconstruction takes its
                # default value. Check those defaults as well as explicit ACLs.
                check_redeclaration(_plugin_settings[name], self._restrictions)
            _service_store.restore("plugin", self, declared=not implicit)
        _plugin_settings[name] = self
        self._initialized = True

    def set(self, is_lazy=True, **changes):
        _active_services(self._generation)
        if _service_store is None or _plugin_settings.get(self.name) is not self:
            raise Unsupported("plugin management requires the active package")
        if self._unbound or self.name != _service_store.name:
            raise KeyError(self.name)
        _service_store.update("plugin", self, changes, is_lazy)


def plugin_settings(name):
    if name not in _plugin_settings:
        from gsuid_core.i18n import t

        raise ValueError(t("插件{plugin_name}不存在!", plugin_name=name))
    return _plugin_settings[name]


def get_plugin_available_prefix(name):
    if _service_store is None and name == _plugin and name not in _plugin_settings:
        return _prefix
    plugin = plugin_settings(name)
    if not plugin.disable_force_prefix and plugin.force_prefix:
        return plugin.force_prefix[0]
    if plugin.disable_force_prefix and plugin.prefix:
        return plugin.prefix[0]
    return ""


def flush_loaded_service_settings():
    if _service_store is not None:
        _service_store._after_load()


def install_services(package, core, store):
    global _service_store
    _service_store = store
    triggers = package("gsuid_core.trigger")
    for name in ("Trigger", "dispatch_sort_key", "gap_chars"):
        setattr(triggers, name, getattr(plugin_trigger, name))

    def bound(function):
        @wraps(function)
        def call(*args, **kwargs):
            _active_services(core.app_life)
            return function(*args, **kwargs)

        return call

    triggers.registry_version = bound(plugin_trigger.registry_version)
    triggers.bump_registry_version = bound(plugin_trigger.bump_registry_version)
    sv = package("gsuid_core.sv")
    sv.SVList = SVList
    sv.SL = SVList()
    sv.SL.plugins = _plugin_settings
    sv.SL.lst = _services
    for base in (SV, Plugins):
        public = type(
            base.__name__,
            (base,),
            {"__module__": sv.__name__, "_service_generation": core.app_life},
        )
        setattr(sv, base.__name__, public)
    sv.modify_func = bound(modify_func)
    index = package("gsuid_core.trigger_index")
    index.SL, index.SV, index.Event = sv.SL, sv.SV, Event
    index.Trigger = triggers.Trigger
    index.gap_chars, index.registry_version = (
        triggers.gap_chars,
        triggers.registry_version,
    )
    public_routes = _routes

    def registered(*, meta_only=False):
        _active_services(core.app_life)
        return _public_triggers(
            public_routes, sv.SL.lst if store is not None else None, meta_only=meta_only
        )

    # Native meta dispatch visits the live service table without using the
    # text candidate cache. Both paths retain only this generation's routes.
    index._registered_routes = registered
    plugin_trigger.install_index(
        index,
        registered,
        lambda: sys.modules.get(index.__name__) is index and not core.app_life.retired,
    )

    def current_settings(plugin_name):
        _active_services(core.app_life)
        return plugin_settings(plugin_name)

    def available_prefix(plugin_name):
        _active_services(core.app_life)
        return get_plugin_available_prefix(plugin_name)

    sv.get_plugin_available_prefix = available_prefix
    sv.get_plugin_prefixs = lambda plugin_name: current_settings(plugin_name).prefix
    sv.get_plugin_prefix = lambda plugin_name: sv.get_plugin_prefixs(plugin_name)[0]
    sv.get_plugin_force_prefixs = lambda plugin_name: current_settings(
        plugin_name
    ).force_prefix
    sv.get_plugin_force_prefix = lambda plugin_name: sv.get_plugin_force_prefixs(
        plugin_name
    )[0]
    return triggers, sv, index
