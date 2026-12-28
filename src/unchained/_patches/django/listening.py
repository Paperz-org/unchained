"""
Whether the client leaves while a request is answered.

What Django does: `ASGIHandler.handle` starts a task that waits for the client to leave, before the view, and cancels
one when the other ends. It is two tasks in 5.2 and 6.0, and `asyncio.TaskGroup` in 6.1.

The problem: most answers are ready before that task has begun. To make it and end it is a part of a small answer.

Ours: `Listening`, in place of the `TaskGroup`. It makes the task the first time the answer waits for something. When
the client leaves, or the server stops, the view is cancelled and the errors are given as `TaskGroup` does.

What it costs: nothing known. A client that leaves is noticed at the same time, since a task can't start before the
answer waits either.
"""

import asyncio
import sys
from collections.abc import Coroutine
from typing import Any, Self


class Listening:
    """
    The `TaskGroup` in which Django answers while it waits for the client to leave: one task, and one view.
    """

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.answering: Any = asyncio.current_task()
        self.task: asyncio.Task[None] | None = None
        self.error: BaseException | None = None

    async def __aenter__(self) -> Self:
        return self

    def create_task(self, listen: Coroutine[Any, Any, None]) -> None:
        self.listen = listen
        self.start = self.loop.call_soon(self._start)

    def _start(self) -> None:
        self.task = self.loop.create_task(self.listen)
        self.task.add_done_callback(self._left)

    def _left(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) and self.answering:
            self.error = error
            self.answering.cancel()

    async def __aexit__(self, kind: object, error: BaseException | None, trace: object) -> None:
        answering, self.answering = self.answering, None
        if self.task:
            self.task.cancel()
        else:
            self.start.cancel()
            self.listen.close()
        # each knows the other: all that they hold would wait for the garbage collector
        del self.task, self.start, self.listen
        left = self.error if self.error and not answering.uncancel() else None
        if isinstance(error, asyncio.CancelledError):
            error = None
            if not left:
                return  # the server stops: that cancellation goes on
        if (left or error) and sys.version_info >= (3, 13) and answering.cancelling():
            # the server stops and the view went on: it comes again
            answering.uncancel()
            answering.cancel()
        if left:
            raise BaseExceptionGroup("unhandled errors in a TaskGroup", [left, *filter(None, [error])])
