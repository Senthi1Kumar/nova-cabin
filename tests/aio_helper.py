"""Run an ``async def`` test on a fresh event loop (the suite has no pytest-asyncio)."""
import asyncio
import functools


def aio(fn):
    @functools.wraps(fn)
    def run(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))
    return run
