"""In-memory schedulers and isolated execution contexts for one plugin generation."""

import asyncio
from contextlib import contextmanager
from contextvars import Context
from functools import wraps
import sys
from threading import RLock
from weakref import WeakSet

from apscheduler.executors.asyncio import AsyncIOExecutor
from apscheduler.job import Job
from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.util import iscoroutinefunction_partial
from port_errors import Unsupported
from resource_httpx import _streams, stream_scope
from service_settings import check_service_mutation


_DEFAULTS = {"misfire_grace_time": 90, "coalesce": True}


class _JobStreams:
    """Close each response on the loop that created it, including sync jobs' private loops."""

    def __init__(self, lease):
        self.lease = lease
        self.bodies = {}
        self.lock = RLock()

    def add(self, body):
        loop = asyncio.get_running_loop()
        with self.lock:
            if self.lease.active:
                self.bodies[body] = loop
            else:
                # A different thread retired the job during response construction.
                loop.call_soon(body.close)

    def discard(self, body):
        with self.lock:
            self.bodies.pop(body, None)

    def __iter__(self):
        with self.lock:
            return iter(tuple(self.bodies))

    def retire(self):
        with self.lock:
            self.lease.active = False
            bodies, self.bodies = self.bodies, {}
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        for body, loop in bodies.items():
            if loop is current or not loop.is_running():
                body.close()
            else:
                try:
                    loop.call_soon_threadsafe(body.close)
                except RuntimeError:
                    if not loop.is_closed():
                        raise
                    body.close()


class _SubmittedJob:
    """Only the executor sees the wrapper. Public jobs retain the plugin's callable."""

    def __init__(self, job, scoped_func):
        self.original = job
        self.func = scoped_func

    def __getattr__(self, name):
        return getattr(self.original, name)

    def __str__(self):
        return str(self.original)


class _StreamExecutor(AsyncIOExecutor):
    def start(self, scheduler, alias):
        super().start(scheduler, alias)
        self.runs = set()

    @contextmanager
    def execution(self, generation):
        with stream_scope():
            lease = _streams.get()
            streams = lease.live = _JobStreams(lease)
            with self._lock:
                if generation is None or self.runs is not generation or not self._scheduler._active():
                    raise asyncio.CancelledError("scheduled generation retired")
                generation.add(streams)
            try:
                yield
            finally:
                try:
                    streams.retire()
                finally:
                    with self._lock:
                        generation.discard(streams)

    def _do_submit_job(self, job, run_times):
        generation = self.runs
        if iscoroutinefunction_partial(job.func):

            async def invoke(*args, **kwargs):
                from plugin_restart import _job

                with self.execution(generation):
                    token = _job.set((self._scheduler, asyncio.current_task()))
                    try:
                        return await job.func(*args, **kwargs)
                    finally:
                        _job.reset(token)

            async def scoped(*args, **kwargs):
                return await asyncio.create_task(
                    invoke(*args, **kwargs), context=Context()
                )
        else:

            def invoke(*args, **kwargs):
                with self.execution(generation):
                    return job.func(*args, **kwargs)

            def scoped(*args, **kwargs):
                return Context().run(invoke, *args, **kwargs)

        # APScheduler handles misfires, coalescing, concurrency and completion.
        # It invokes the wrapper separately for every run time that actually executes.
        Context().run(super()._do_submit_job, _SubmittedJob(job, scoped), run_times)

    def shutdown(self, wait=True):
        with self._lock:
            running, self.runs = tuple(self.runs), None
        for streams in running:
            streams.retire()
        super().shutdown(wait)


def _mutation(method):
    @wraps(method)
    def invoke(self, *args, **kwargs):
        check_service_mutation()
        return method(self, *args, **kwargs)

    return invoke


class GenerationScheduler(AsyncIOScheduler):
    _owner = None

    # Job.modify/remove/etc. delegate to the owning scheduler. Guard these
    # entry points too, including descriptors captured before the read.
    shutdown = _mutation(AsyncIOScheduler.shutdown)
    pause = _mutation(AsyncIOScheduler.pause)
    modify_job = _mutation(AsyncIOScheduler.modify_job)
    reschedule_job = _mutation(AsyncIOScheduler.reschedule_job)
    pause_job = _mutation(AsyncIOScheduler.pause_job)
    resume_job = _mutation(AsyncIOScheduler.resume_job)
    remove_job = _mutation(AsyncIOScheduler.remove_job)
    remove_all_jobs = _mutation(AsyncIOScheduler.remove_all_jobs)
    add_listener = _mutation(AsyncIOScheduler.add_listener)
    remove_listener = _mutation(AsyncIOScheduler.remove_listener)

    def __init__(self, gconfig=None, **options):
        self._sealed = False
        self._children = WeakSet()
        if self._owner is None:
            self._lifetime = self._shutdown_event = None
            options.setdefault("timezone", "Asia/Shanghai")
            options.setdefault("job_defaults", dict(_DEFAULTS))
        else:
            self._lifetime = self._owner._lifetime
            self._shutdown_event = self._owner._shutdown_event
        super().__init__(gconfig or {}, **options)
        if self._owner is not None:
            self._owner._children.add(self)

    async def stop_generation(self):
        """Retire explicit schedulers too, even if plugin startup failed."""
        # A plugin can request shutdown immediately before relinquishing control.
        # Run any pending APScheduler shutdown callbacks before issuing our own.
        await asyncio.sleep(0)
        for scheduler in (self, *self._children):
            if scheduler.running:
                scheduler.shutdown(wait=False)
        # AsyncIOScheduler defers shutdown to its event loop.
        await asyncio.sleep(0)

    def _apply_profile(self, config):
        # The supervisor allocates this scheduler before importing the
        # profile. Capture its defaults once, before exposing it to plugins.
        if self.running or self._lifetime is not None:
            raise Unsupported("scheduler is already bound to a plugin generation")
        self._job_defaults["misfire_grace_time"] = config.get_config("misfire_grace_time")
        return {key: self._job_defaults[key] for key in _DEFAULTS}

    def _active(self):
        return self._lifetime is None or (
            not self._lifetime.retired
            and sys.modules.get("gsuid_core.app_life") is self._lifetime
            and not self._shutdown_event.is_set()
        )

    def _check_active(self):
        if not self._active():
            raise Unsupported("scheduler belongs to a stopped plugin generation")

    @_mutation
    def start(self, paused=False):
        # Manual shutdown and restart are valid inside one live generation.
        self._check_active()
        return super().start(paused)

    @_mutation
    def resume(self):
        self._check_active()
        return super().resume()

    @_mutation
    @wraps(AsyncIOScheduler.add_job)
    def add_job(self, *args, **kwargs):
        self._check_active()
        return super().add_job(*args, **kwargs)

    def _private_only(self):
        if self._sealed:
            raise Unsupported("the worker owns its in-memory scheduler configuration")

    @_mutation
    def configure(self, *args, **kwargs):
        if self._owner is None:
            self._private_only()
        else:
            self._owner._check_active()
        return super().configure(*args, **kwargs)

    def _configure(self, config):
        # Check the merged configuration, including APScheduler's dotted keys.
        if config.get("jobstores") or config.get("executors") or config.get("event_loop"):
            raise Unsupported("the worker owns scheduler stores, executors and event loops")
        config["jobstores"] = {"default": MemoryJobStore()}
        config["executors"] = {"default": _StreamExecutor()}
        self._sealed = False
        try:
            super()._configure(config)
        finally:
            self._sealed = True

    def add_jobstore(self, *args, **kwargs):
        self._private_only()
        return super().add_jobstore(*args, **kwargs)

    def remove_jobstore(self, *args, **kwargs):
        self._private_only()
        return super().remove_jobstore(*args, **kwargs)

    def add_executor(self, *args, **kwargs):
        self._private_only()
        return super().add_executor(*args, **kwargs)

    def remove_executor(self, *args, **kwargs):
        self._private_only()
        return super().remove_executor(*args, **kwargs)

    def scheduled_job(self, *args, **kwargs):
        kwargs.pop("replace_existing", None)
        return super().scheduled_job(*args, **kwargs)

    def wakeup(self):
        # A timer may still be queued when shutdown drops the loop. Neither
        # the timer nor its listeners may inherit a foreground delivery grant.
        loop = self._eventloop
        if loop is not None and self._active():
            loop.call_soon_threadsafe(self._run_wakeup, context=Context())

    def _run_wakeup(self):
        self._stop_timer()
        if self.running and self._active():
            self._start_timer(self._process_jobs())

    def _start_timer(self, wait_seconds):
        self._stop_timer()
        loop = self._eventloop
        if wait_seconds is not None and loop is not None and self._active():
            self._timeout = loop.call_later(wait_seconds, self.wakeup, context=Context())


def _scheduler_type(owner):
    """Bind plugin-created schedulers to the same lifetime without host grants."""
    class _GsScheduler(GenerationScheduler):
        _owner = owner
        __module__ = "gsuid_core.aps"

    return _GsScheduler


def install_scheduler(module, scheduler):
    from gsuid_core import app_life
    from gsuid_core.config import core_config
    from gsuid_core.shutdown import shutdown_event
    from plugin_scheduler_helpers import bind

    module.job_defaults = scheduler._apply_profile(core_config)
    scheduler._lifetime, scheduler._shutdown_event = app_life, shutdown_event
    module.scheduler = scheduler
    module._GsScheduler = _scheduler_type(scheduler)
    module._GsAsyncIOExecutor = _StreamExecutor
    module.AsyncIOScheduler = AsyncIOScheduler
    module.AsyncIOExecutor = AsyncIOExecutor
    module.Job = Job
    module.misfire_grace_time = module.job_defaults["misfire_grace_time"]
    for name, value in bind(scheduler).items():
        setattr(module, name, value)
    return module
