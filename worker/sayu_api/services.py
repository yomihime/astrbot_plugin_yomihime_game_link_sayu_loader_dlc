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
from plugin_service_store import PLUGIN_OPTIONS, default_empty_prefix
from port_errors import IssuerUnavailable, MissingPort, Unsupported
from service_settings import check_service_mutation
from target_transport import UnsupportedMessage


class _RouteRegistry:
    """Keep decorator ownership separate from the plugin's mutable TL."""

    def __init__(self):
        self.slots = {}

    def register(self, service, mode, key, route):
        route._declaration = object()
        self.slots[service, mode, key] = (route, route.func, route._declaration)
        route.func._registered_service = service
        service.TL.setdefault(mode, {})[key] = route

    def accepts(self, service, mode, key, route):
        slot = self.slots.get((service, mode, key))
        if slot is None or not isinstance(route, plugin_trigger.Trigger):
            return False
        original, callback, declaration = slot
        if getattr(route, "_declaration", None) is not declaration:
            return False
        if route.sv is not service or route.type != mode or route.head != key:
            return False
        # A replacement may reuse the callback registered for this exact slot.
        # Preserve in-place updates on the original trigger only.
        return route.func is callback or (
            route is original and getattr(route.func, "_registered_service", service) is service
        )

    def __iter__(self):
        for service, mode, key in self.slots:
            route = service.TL.get(mode, {}).get(key)
            if self.accepts(service, mode, key, route):
                yield route

    def __len__(self):
        return sum(1 for _ in self)

    def clear(self):
        self.slots.clear()


_routes = _RouteRegistry()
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
    _routes, _plugin_settings, _services = _RouteRegistry(), {}, {}
    plugin_trigger.bump_registry_version()
    _account_routes.clear()
    _plugin, _prefix = plugin, prefix
    _service_store = None


def current_plugin_settings():
    return _plugin_settings.get(_service_store.name if _service_store else _plugin)


def profile_enabled():
    # A package containing only named SDK declarations can have no Plugins
    # object for its source package. Its persisted disable switch still applies.
    return _service_store is None or _service_store.get(_service_store.name).get(
        "enabled", True
    )


@contextmanager
def registration_scope():
    previous = _routes.slots.copy()
    live = {(r.sv, r.type, r.head): r for r in _routes}
    try:
        yield
    except BaseException:
        # A decorator can replace a route in another module's existing SV.
        # Restore a copied trigger as-is, without resurrecting deleted keys.
        for service, mode, key in _routes.slots:
            prior = live.get((service, mode, key))
            if prior is not None:
                service.TL.setdefault(mode, {})[key] = prior
            elif mode in service.TL:
                service.TL[mode].pop(key, None)
                if not service.TL[mode]:
                    del service.TL[mode]
        _routes.slots = previous
        plugin_trigger.bump_registry_version()
        raise


@contextmanager
def private_service_registration(plugin):
    """Collect a built-in's native decorators under its own package settings."""
    global _routes, _plugin_settings, _plugin, _service_store
    original = _routes, _plugin_settings, _plugin, _service_store
    _routes, _plugin_settings, _plugin, _service_store = _RouteRegistry(), {}, plugin, None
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
            MissingPort,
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
    # Package services are owned by SL.lst. A plugin can remove one and
    # invalidate the index. Declaration-only profiles have no public registry.
    services = (
        registry.values()
        if registry is not None
        else dict.fromkeys(r.sv for r in public_routes)
    )
    for service in services:
        buckets = (("meta", service.TL.get("meta", {})),) if meta_only else service.TL.items()
        for mode, bucket in buckets:
            for key, route in bucket.items():
                if public_routes.accepts(service, mode, key, route):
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


def _service_owner(plugin_name, plugins):
    owner = (plugin_name or "").strip()
    if plugins is not None:
        if (
            not isinstance(plugins, Plugins)
            or _plugin_settings.get(plugins.name) is not plugins
            or plugins._generation is not sys.modules["gsuid_core.app_life"]
            or (owner and plugins.name != owner)
        ):
            raise Unsupported("service owner is not the active plugin declaration")
        owner = plugins.name
    return owner or (_service_store.name if _service_store else _plugin)


class SV:
    is_initialized = False
    aside = None
    self_plugin_name = ""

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
            if kwargs.get("plugin_name") or kwargs.get("plugins") is not None:
                owner = _service_owner(kwargs.get("plugin_name"), kwargs.get("plugins"))
                if owner != existing.self_plugin_name:
                    raise Unsupported("conflicting plugin declarations for one service")
            check_redeclaration(existing, {**positional, **kwargs})
            return existing
        # Some extensions use SV.__new__ and populate the fields directly.
        # Bind the generation now, but only publish a fully initialized service.
        service = super().__new__(cls)
        service.name = name
        service._generation = cls._service_generation
        service._registry = _routes
        service.TL = {}
        return service

    # Keep the native defaults visible to plugin introspection. Each instance
    # takes its own copies before any registration or configuration changes.
    def __init__(
        self,
        name="",
        pm=6,
        priority=5,
        enabled=True,
        area="ALL",
        black_list=[],
        white_list=[],
        aside=None,
        *,
        plugin_name=None,
        plugins=None,
    ):
        if self.is_initialized:
            if aside is not None:
                check_service_mutation()
                self.aside = aside
            return
        self.pm = pm
        self.priority = priority
        self.area = area
        self.enabled = enabled
        self.aside = aside
        self.white_list, self.black_list = list(white_list), list(black_list)
        self._bind_declaration(plugin_name, plugins)

    def _bind_declaration(self, plugin_name=None, plugins=None):
        check_service_mutation()
        _active_services(self._generation)
        # Plugins may insert their manually populated SV in SL.lst before
        # attaching its first trigger. A distinct owner still wins the slot.
        if self._registry is not _routes or (
            _service_store is not None and _services.get(self.name, self) is not self
        ):
            raise Unsupported("service declaration outside its original scope")
        if plugins is None:
            plugins = getattr(self, "plugins", None)
        self.self_plugin_name = _service_owner(plugin_name, plugins)
        self._restrictions = {
            "pm": self.pm,
            "area": self.area,
            "black_list": tuple(self.black_list),
            "white_list": tuple(self.white_list),
        }
        self._acl_blocked = bool(self.black_list or self.white_list)
        if _service_store is not None:
            owner = self.self_plugin_name
            self.plugins = _plugin_settings.get(owner) or Plugins(
                owner, allow_empty_prefix=_IMPLICIT_PREFIX
            )
            self._declared_plugins = self.plugins
            _service_store.restore("service", self)
            sys.modules["gsuid_core.sv"].SL.detail_lst.setdefault(
                self.plugins, []
            ).append(self)
            self.plugins._has_services = True
            _services[self.name] = self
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
            check_service_mutation()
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
            # Literal overrides bypass the plugin's prefix list, including
            # forced prefixes. Stable order breaks ties for overlapping regexes.
            if mode in {"message", "meta", "file"}:
                prefixes = ("",)
            elif isinstance(prefix, str):
                prefixes = (prefix,)
            elif prefix:
                prefixes = (settings.prefixes if settings else (_prefix,)) or ("",)
            else:
                prefixes = ("",)
            for word in words:
                if not isinstance(word, str):
                    raise ValueError("invalid trigger keyword")
                if word in self.TL:
                    continue
                for literal_prefix in prefixes:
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
                    _routes.register(self, mode, literal_prefix + word, route)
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
        return self._on("meta", event_name, block=block, prefix=False, aside=aside)


class Plugins:
    _has_services = False

    def __hash__(self):
        return hash(f"{self.name}{self.priority}{self.pm}{self.area}")

    def __eq__(self, other):
        return isinstance(other, Plugins) and (self.name, self.pm, self.priority) == (
            other.name,
            other.pm,
            other.priority,
        )

    def __getattr__(self, key):
        if key in PLUGIN_OPTIONS:
            value = self._routing[key]
            return list(value) if isinstance(value, tuple) else value
        raise AttributeError(key)

    def __setattr__(self, key, value):
        if (key in ("enabled", "priority") and self._has_services
                and self.__dict__.get("_unbound") and _service_store is not None):
            _active_services(self._generation)
            _service_store.check_replacement()
        if key in PLUGIN_OPTIONS and not self.__dict__.get("_unbound"):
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
            if current._unbound and current._has_services:
                _service_store.check_replacement()
            if current._unbound and not current._has_services:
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

    # Keep the native defaults visible to plugin introspection. Each instance
    # takes its own copies before any registration or configuration changes.
    def __init__(
        self,
        name="",
        pm=6,
        priority=5,
        enabled=True,
        area="SV",
        black_list=[],
        white_list=[],
        bot_white_list=[],
        bot_black_list=[],
        sv={},
        prefix=[],
        force_prefix=[],
        disable_force_prefix=False,
        allow_empty_prefix=None,
        force=False,
        alias=[],
        runtime_mode="in_process",
        worker_max_memory_mb=0,
        worker_auto_restart=True,
        worker_concurrency=16,
    ):
        check_service_mutation()
        if _service_store is None and name != _plugin:
            raise Unsupported("unsupported plugin configuration")
        # Additional named declarations can own services within this package.
        # They never acquire an independent store or dispatch authority.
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
                default_empty_prefix(prefix, force_prefix)
                if allow_empty_prefix is None
                else allow_empty_prefix
            ),
            "alias": tuple(alias),
            "runtime_mode": runtime_mode,
            "worker_max_memory_mb": worker_max_memory_mb,
            "worker_auto_restart": worker_auto_restart,
            "worker_concurrency": worker_concurrency,
        }
        if not self._unbound and getattr(self, "_initialized", False):
            if _service_store is not None and name == _service_store.name:
                _service_store.redeclare(self, routing, enabled, priority)
            return
        restrictions = {
            "pm": pm,
            "area": area,
            "black_list": tuple(black_list),
            "white_list": tuple(white_list),
            "bot_white_list": tuple(bot_white_list),
            "bot_black_list": tuple(bot_black_list),
        }
        current = _plugin_settings.get(name)
        if current and (current._has_services or (force and not self._unbound)):
            # Even omitted defaults may weaken an already bound declaration.
            check_redeclaration(current, restrictions)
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
        self._restrictions = restrictions
        self._acl_blocked = bool(
            black_list or white_list or bot_black_list or bot_white_list
        )
        if _service_store is not None and not self._unbound:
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
    services, plugins, details = sv.SL.lst, sv.SL.plugins, sv.SL.detail_lst

    def registered(*, meta_only=False):
        _active_services(core.app_life)
        return _public_triggers(
            public_routes, sv.SL.lst if store is not None else None, meta_only=meta_only
        )

    # Native meta dispatch visits the live service table without using the
    # text candidate cache. Both paths retain only this generation's routes.
    index._registered_routes = registered
    discard_index = plugin_trigger.install_index(
        index,
        registered,
        lambda: sys.modules.get(index.__name__) is index and not core.app_life.retired,
    )

    def retire_services():
        if not core.app_life.retired:
            raise Unsupported("service retirement requires a stopped generation")
        # These registries are private to this installation.
        # Do not reset module globals: another installation may own them now.
        discard_index()
        public_routes.clear()
        # Dispatch imports this list by reference and reuses it on startup.
        if _routes is public_routes:
            _account_routes.clear()
        for service in services.values():
            if isinstance(service, sv.SV):
                service.is_initialized = False
        services.clear()
        plugins.clear()
        details.clear()

    sv._retire_services = retire_services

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
