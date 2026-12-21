"""Observe the actual tool wait and cancellation boundaries."""
import asyncio
from unittest.mock import patch, Mock

from experiments.agent_assistant import tools, sandbox


async def registered(task):
    entered = asyncio.Event()
    real_sleep = asyncio.sleep

    async def observe(delay, *args, **kwargs):
        if asyncio.current_task() is task and delay == 1:
            entered.set()
        return await real_sleep(delay, *args, **kwargs)

    with patch.object(tools, 'asyncio', Mock(wraps=asyncio, sleep=observe)):
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert not task.done()
        except BaseException:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise


async def cancel_twice(task):
    resumed = asyncio.Queue()
    shield = asyncio.shield

    def observe(inner):
        future = shield(inner)
        if asyncio.current_task() is task:
            resumed.put_nowait(True)
        return future

    with patch.object(sandbox, 'asyncio', Mock(wraps=asyncio, shield=observe,
                                               CancelledError=asyncio.CancelledError)):
        for _ in range(2):
            task.cancel()
            await asyncio.wait_for(resumed.get(), 5)
            assert not task.done()
