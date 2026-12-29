"""Host telemetry has no grant in a plugin worker."""

from port_errors import Unsupported


async def get_cpu_info():
    raise Unsupported("host CPU telemetry is unavailable")


async def get_memory_info():
    raise Unsupported("host memory telemetry is unavailable")


async def get_disk_info():
    raise Unsupported("host disk telemetry is unavailable")


async def get_network_info():
    raise Unsupported("host network telemetry is unavailable")


async def get_swap_info():
    raise Unsupported("host swap telemetry is unavailable")
