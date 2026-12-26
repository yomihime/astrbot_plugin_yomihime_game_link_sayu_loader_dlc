"""Synthetic computation declarations. Top-level effects must never run in the child."""

import asyncio
import math
import os

from gsuid_core.pool import to_process


def identity():
    return os.getpid()


def calculate(values, *, scale=2):
    total = 0
    for value in values:
        total += value ** 2
    return {"score": math.sqrt(total) * scale, "data": (b"payload", values[::-1])}


async def later(value, delay=0):
    await asyncio.sleep(delay)
    return value


def busy():
    count = 0
    for _ in range(50000):
        for _ in range(50000):
            count += 1
    return count


def failed():
    raise ValueError("invalid score")


@to_process
def decorated(value):
    return value + 1


def read_private(path):
    return open(path)


def network():
    import socket
    return socket.socket()


def environment():
    return os.environ


def opaque():
    return identity


def oversized():
    return [0] * 10000000
