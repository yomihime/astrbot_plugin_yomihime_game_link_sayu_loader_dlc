"""Private persisted activation and dispatch priority for one plugin profile."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from plugin_service_store import ProfileServiceStore
from port_errors import MissingPort


@dataclass
class _ManagementGrant:
    writable: bool
    profile: object
    service_read: bool
    references: list = field(default_factory=list)
    on_release: set = field(default_factory=set)


_grant = ContextVar("sayu_service_management", default=None)
_active_profile = None


@contextmanager
def management_scope(*, writable=False, service_read=False):
    previous = _grant.get()
    if writable and (service_read or previous is not None and not previous.writable):
        raise MissingPort("read-only service management scope")
    profile = previous.profile if previous is not None else _active_profile
    grant = _ManagementGrant(writable, profile, service_read or bool(previous and previous.service_read))
    token = _grant.set(grant)
    try:
        yield
    finally:
        try:
            # Refresh the tree before detaching any of its child references.
            for reference in grant.references:
                reference._finish()
        finally:
            grant.writable = False
            _grant.reset(token)
            for reference in grant.references:
                reference._detach()
            grant.references.clear()
            for release in grant.on_release:
                release()
            grant.on_release.clear()


def service_read_active():
    grant = _grant.get()
    return grant is not None and grant.service_read


def check_service_mutation():
    """A dependency call has a read grant, including in tasks it spawns."""
    if service_read_active():
        from port_errors import Unsupported

        raise Unsupported("dependency reads cannot modify shared worker state")


class ServiceSettings(ProfileServiceStore):
    def __init__(self, root, plugin=None, *, lifetime=None):
        self._lifetime = lifetime
        super().__init__(root, root.name if plugin is None else plugin, _grant)

    def _check_active(self):
        if self._lifetime is not None and self._lifetime.retired:
            self._active = False
        super()._check_active()


def select_service_profile(root, plugin, enabled, *, lifetime):
    global _active_profile
    if _active_profile is not None:
        _active_profile._active = False
    _active_profile = None
    if enabled:
        _active_profile = ServiceSettings(root, plugin, lifetime=lifetime)
    return _active_profile
