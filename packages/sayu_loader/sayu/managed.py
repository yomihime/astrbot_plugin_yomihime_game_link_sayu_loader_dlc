"""The installed private entry point delegates to independently bound workers."""

import asyncio
from pathlib import Path

from .. import _api_v2 as ygl
from . import activation
from .module import Module


class ManagedFactory:
    async def create(self, services):
        def selected():
            root = Path(__file__).resolve().parents[3]
            bindings = activation.bindings(activation.data_root(), activation.release_id(root))
            return bindings, activation.windows_cache()

        workers, cache = await asyncio.to_thread(selected)
        return ManagedModule({
            name: Module("sayu", services, prepared=binding, generation_root=cache)
            for name, binding in workers.items()
        })


class ManagedModule:
    def __init__(self, modules):
        self.modules = modules
        self.commands = {name: m.handlers().capabilities["direct"] for name, m in modules.items()}
        self.ready = False

    def handlers(self):
        return ygl.ModuleHandlers({"direct": self}, {}, {})

    async def start(self):
        try:
            async with asyncio.TaskGroup() as group:
                for module in self.modules.values():
                    group.create_task(module.start())
        except BaseException:
            await self.stop()
            raise
        self.ready = True

    async def stop(self):
        self.ready = False
        await asyncio.gather(*(module.stop() for module in self.modules.values()))

    async def check_health(self):
        reports = await asyncio.gather(*(m.check_health() for m in self.modules.values()))
        available = self.ready and all(
            r.capabilities["direct"].status == ygl.HealthStatus.AVAILABLE for r in reports
        )
        status = ygl.HealthStatus.AVAILABLE if available else ygl.HealthStatus.UNAVAILABLE
        return ygl.HealthReport({"direct": ygl.CapabilityHealth(status)})

    async def invoke(self, context, parameters):
        if not self.ready:
            raise ygl.ServiceUnavailable()
        if len(self.commands) == 1:
            (command,) = self.commands.values()
        else:
            parts = parameters["text"].split(maxsplit=1)
            if len(parts) != 2 or parts[0] not in self.commands:
                raise ygl.InvalidInvocation()
            command = self.commands[parts[0]]
            parameters = {"text": parts[1]}
        return await command.invoke(context, parameters)
