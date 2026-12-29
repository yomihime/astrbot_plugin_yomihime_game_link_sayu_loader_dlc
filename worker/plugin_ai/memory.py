"""Delivery-private in-process GsCore observation queues."""

from collections import deque
from queue import Queue
from types import SimpleNamespace

from port_errors import Unsupported


class _ObservationQueue(Queue):
    def __init__(self, owner, expected):
        self._owner = owner
        self._expected = expected
        super().__init__(maxsize=10_000)

    def _init(self, maxsize):
        self._records = deque()

    def _check(self):
        if self._owner() != self._expected:
            raise Unsupported("observations belong to another history partition")

    @property
    def queue(self):
        # Native snapshot_pending_records reads this attribute under mutex.
        # Queue's own _put, _get and _qsize also go through the same check.
        self._check()
        return self._records

    def task_done(self):
        self._check()
        return super().task_done()

    def join(self):
        self._check()
        return super().join()

    def _retire(self):
        with self.mutex:
            self._records.clear()
            self.unfinished_tasks = 0
            self.not_empty.notify_all()
            self.not_full.notify_all()
            self.all_tasks_done.notify_all()


class Observations:
    def __init__(self, check):
        self._check = check
        self._partitions = {}

    def _key(self):
        self._check()
        from gsuid_core.message_history import get_history_manager

        return get_history_manager().store.partition(allow_unbound=True)

    def current(self):
        key = self._key()
        if key not in self._partitions:
            self._partitions[key] = SimpleNamespace(
                _observation_queue=_ObservationQueue(self._key, key),
                _KNOWN_BOT_SELF_IDS=set(),
                _recent_contents={},
            )
        return self._partitions[key]

    def retire(self):
        for state in self._partitions.values():
            state._observation_queue._retire()
            state._KNOWN_BOT_SELF_IDS.clear()
            state._recent_contents.clear()
        self._partitions.clear()
