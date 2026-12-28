"""Noticing that a client leaves: what stands in for the `TaskGroup` of Django gives the same end."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from unchained._patches.django.listening import Listening


class Left(Exception):
    pass


class Done(Exception):
    pass


async def pause(turns: int) -> None:
    """Of the event loop, not of a clock: a busy machine changes nothing."""
    for _ in range(turns):
        await asyncio.sleep(0)


async def quick(seen: list[str]) -> None:
    seen.append("answered")


async def turns(seen: list[str]) -> None:
    await pause(5)
    seen.append("answered")


async def waits(seen: list[str]) -> None:
    try:
        await pause(100)
        seen.append("answered")
    except asyncio.CancelledError:
        seen.append("cancelled")
        raise


async def goes_on(seen: list[str]) -> None:
    try:
        await pause(100)
    except asyncio.CancelledError:
        seen.append("goes on")
    await asyncio.sleep(0)
    seen.append("answered")


async def breaks(seen: list[str]) -> None:
    raise ValueError("view")


async def breaks_when_cancelled(seen: list[str]) -> None:
    try:
        await pause(100)
    except asyncio.CancelledError:
        raise ValueError("cleaning") from None
    raise ValueError("late")


async def stays() -> None:
    await asyncio.Event().wait()


async def leaves() -> None:
    await pause(40)
    raise Left


async def has_left() -> None:
    raise Left


async def says_nonsense() -> None:
    raise AssertionError("message")


async def ends() -> None:
    pass


VIEWS = [quick, turns, waits, goes_on, breaks, breaks_when_cancelled]
CLIENTS = [stays, leaves, has_left, says_nonsense, ends]


async def answer(group: Any, view: Callable[[list[str]], Awaitable[None]], client: Any, stop: bool) -> Any:
    """As `ASGIHandler.handle` of Django 6.1."""
    seen: list[str] = []

    async def handle() -> None:
        try:
            try:
                async with group() as tasks:
                    tasks.create_task(client())
                    await view(seen)
                    raise Done
            except* (Done, Left):
                pass
        except BaseExceptionGroup as errors:
            if len(errors.exceptions) == 1:
                raise errors.exceptions[0] from None
            raise
        seen.append("closed")
        await asyncio.sleep(0)  # a cancellation that is left would come here
        seen.append("ended")

    task = asyncio.create_task(handle())
    if stop:
        await pause(20)
        task.cancel()
    [result] = await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    left = [one for one in asyncio.all_tasks() if one is not asyncio.current_task()]
    return seen, repr(result), task.cancelled(), left


@pytest.mark.parametrize("stop", [False, True])
@pytest.mark.parametrize("client", CLIENTS)
@pytest.mark.parametrize("view", VIEWS)
def test_as_a_task_group(view: Any, client: Any, stop: bool) -> None:
    def ends_with(group: Any) -> Any:
        return asyncio.run(answer(group, view, client, stop))

    assert ends_with(Listening) == ends_with(asyncio.TaskGroup)


def test_no_task_for_a_view_that_does_not_wait() -> None:
    async def tasks(view: Any) -> int:
        made: list[Any] = []

        def make(loop: asyncio.AbstractEventLoop, coroutine: Any, **options: Any) -> asyncio.Task[Any]:
            made.append(coroutine)
            return asyncio.Task(coroutine, loop=loop, **options)

        asyncio.get_running_loop().set_task_factory(make)
        await answer(Listening, view, stays, False)
        return len(made)

    assert asyncio.run(tasks(quick)) == 1  # that of `answer`
    assert asyncio.run(tasks(turns)) == 2
