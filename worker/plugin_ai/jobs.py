"""Keep user-selected scheduler IDs from addressing unrelated jobs."""

from weakref import ref

from plugin_ai.store import owner
from port_errors import Unsupported


class PrivateJobs:
    def __init__(self, scheduler, check):
        self.scheduler = scheduler
        self.check = check
        self._owners = {}

    def _lookup(self, job_id):
        self.check()
        account = owner(write=True)
        key = account.adapter, account.actor
        job = self.scheduler.get_job(job_id)
        entry = self._owners.get(job_id)
        if job is not None and (entry is None or entry[0] != key or entry[1]() is not job):
            raise Unsupported("job belongs to another user or service")
        return job, key

    def add_job(self, *, func, id, **options):
        from gsuid_core.ai_core.scheduled_task.executor import execute_scheduled_task

        if func is not execute_scheduled_task or options.get("args") != [id] or not id:
            raise Unsupported("invalid scheduled task")
        _, key = self._lookup(id)
        job = self.scheduler.add_job(func=func, id=id, **options)

        def forget(weak):
            current = self._owners.get(id)
            if current and current[1] is weak:
                self._owners.pop(id)

        self._owners[id] = (key, ref(job, forget))
        return job

    def get_job(self, job_id):
        return self._lookup(job_id)[0]

    def modify_job(self, job_id, **changes):
        self._lookup(job_id)
        return self.scheduler.modify_job(job_id, **changes)

    def pause_job(self, job_id):
        self._lookup(job_id)
        return self.scheduler.pause_job(job_id)

    def remove_job(self, job_id):
        self._lookup(job_id)
        self.scheduler.remove_job(job_id)
        self._owners.pop(job_id, None)
