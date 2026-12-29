"""One-use write receipts from the private worker's trusted response adapter."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic

import plugin_bindings
from plugin_record_tasks import current_generation, record_owner
from port_errors import Unsupported

ERROR = "account field update requires its current owner-issued receipt"
_current = ContextVar("derived_field_issuance", default=None)


def scoped():
    return _current.get() is not None


@dataclass(repr=False)
class Receipt:
    scope: object
    owner: object
    actor: str
    adapter: str
    generation: object
    task: object
    role: str
    region: str
    token: str
    device: str
    bat: str
    expires: float
    claimed: bool = False
    inserted_id: int | None = None

    def check(self):
        if (self.scope is not _current.get() or self.scope.get(self.task) is not self
                or not self.owner.active or self.owner is not plugin_bindings._current.get()
                or (self.owner.actor, self.owner.adapter) != (self.actor, self.adapter)
                or self.owner.record_generation is not self.generation
                or self.generation is not current_generation() or monotonic() >= self.expires
                or self.task.done() or self.task.cancelling()):
            raise Unsupported(ERROR)


@contextmanager
def issuance_scope():
    if plugin_bindings._current.get() is not None or _current.get() is not None:
        raise Unsupported(ERROR)
    pending = {}
    scope_token = _current.set(pending)
    active = True

    def issue(*, role, region, token, device, bat):
        owner = plugin_bindings._current.get()
        generation = current_generation()
        task = asyncio.current_task()
        if (not active or _current.get() is not pending or owner is None or not owner.active or owner.writable
                or not owner.account_records or generation is None or owner.record_generation is not generation
                or task is None or task.cancelling()
                or (owner.task is not task and not record_owner(generation.runtime(), owner, task))
                or any(type(v) is not str or not v for v in (role, region, token, device, bat))):
            raise Unsupported(ERROR)
        pending[task] = Receipt(
            pending, owner, owner.actor, owner.adapter, generation, task, role, region,
            token, device, bat, monotonic() + 10,
        )

    try:
        yield issue
    finally:
        active = False
        pending.clear()
        _current.reset(scope_token)


def pending():
    scope = _current.get()
    receipt = scope.get(asyncio.current_task()) if scope is not None else None
    return receipt if receipt and not receipt.claimed else None


def claim(filters, changes, mapping):
    receipt = pending()
    if receipt is None:
        raise Unsupported(ERROR)
    receipt.check()
    key, partition = mapping.partition
    expected = {mapping.role: receipt.role, key: partition}
    update = {mapping.value: receipt.bat}
    if type(filters) is dict and mapping.user in filters:
        expected.update({mapping.user: receipt.actor, mapping.adapter: receipt.adapter})
        update.update({mapping.device: receipt.device, key: partition})
    if not (matches(filters, expected) and matches(changes, update)):
        raise Unsupported(ERROR)
    receipt.claimed = True
    return receipt


def matches(actual, expected):
    return (type(actual) is dict and actual.keys() == expected.keys()
            and all(type(actual[k]) is type(v) and actual[k] == v for k, v in expected.items()))
