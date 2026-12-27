"""asgiref's `Local`, with a cheaper answer for a name it does not have."""

import asyncio
import threading

import pytest
from asgiref.local import Local
from asgiref.sync import sync_to_async

import unchained  # noqa: F401 - applies it


@pytest.mark.parametrize("thread_critical", [False, True])
def test_names_that_are_there_or_not(thread_critical: bool) -> None:
    async def names() -> None:
        local = Local(thread_critical)
        with pytest.raises(AttributeError, match="no attribute 'name'"):
            _ = local.name
        assert getattr(local, "name", 1) == 1
        local.name = None
        assert local.name is None
        assert not hasattr(local, "other")
        del local.name
        assert not hasattr(local, "name")
        with pytest.raises(AttributeError):
            del local.name

    asyncio.run(names())


def test_another_thread_only_sees_what_is_carried_to_it() -> None:
    async def seen() -> list[int]:
        local, critical, found = Local(), Local(thread_critical=True), list[int]()
        local.name = critical.name = 1
        found.append(await sync_to_async(lambda: getattr(local, "name", 0))())
        found.append(await sync_to_async(lambda: getattr(critical, "name", 0))())
        thread = threading.Thread(target=lambda: found.append(getattr(local, "name", 0)))
        thread.start()
        thread.join()
        return found

    assert asyncio.run(seen()) == [1, 0, 0]
