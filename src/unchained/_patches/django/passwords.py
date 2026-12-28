"""
Async code hashes passwords in threads made for that, where the other requests do not wait for it.

What Django does: a hash is slow on purpose, a large part of a second. Async code of Django 5.2 and 6.0 does it on the
event loop, so every other request waits: the login, the unknown users, `acreate_user`. Django 6.1 has a thread for the
login only. It is one of those that asyncio keeps for all uses, 32 at most.

The problem with those: each hash takes memory on purpose too, 100 MB with Argon2. Many logins at once would take 32
times that, and hold the threads that `asyncio.to_thread` and the search of host names need.

Ours: as many threads as there are processors, for hashes only. More would not go faster, since a hash only computes.
The memory is that of so many hashes at most, and a login waits for its turn. Only Django's code goes there. What the
project adds, a `set_password` of its own for instance, runs in the thread of the request, where the ORM works.

What it changes: several hashes go on at once, on all processors, where Django 5.2 does one at a time.

`tests/patches/test_copies.py` fails when a version of Django changes one of the functions that are copied here.
"""

import os
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Any

import django
from asgiref.sync import sync_to_async
from django.apps import apps
from django.contrib.auth import hashers
from django.contrib.auth.apps import AuthConfig

from ..own import is_own

_LOGIN_BLOCKS = django.VERSION < (6, 1)

_ready: Any = AuthConfig.ready


@lru_cache(maxsize=1)
def _threads() -> ThreadPoolExecutor:
    count = getattr(os, "process_cpu_count", os.cpu_count)  # those this process may use, from Python 3.13
    return ThreadPoolExecutor(count() or 1, "unchained-hash")


# a process that is forked has none of the threads of its parent
os.register_at_fork(after_in_child=_threads.cache_clear)


async def _hash(function: Any, *args: Any, **kwargs: Any) -> Any:
    return await sync_to_async(function, thread_sensitive=False, executor=_threads())(*args, **kwargs)


async def _set_password(user: Any, password: Any) -> None:
    """`user.set_password`: Django's only hashes, that of the project may do anything else."""
    if is_own(user.set_password):
        await _hash(user.set_password, password)
    else:
        await sync_to_async(user.set_password)(password)


async def _acheck(password: Any, encoded: Any, setter: Any = None, preferred: Any = "default") -> bool:
    """`hashers.acheck_password`, which is on the event loop before Django 6.1, and in a thread of asyncio since."""
    is_correct, must_update = await _hash(hashers.verify_password, password, encoded, preferred=preferred)
    if setter and is_correct and must_update:
        await setter(password)
    return bool(is_correct)


async def _acheck_password(self: Any, raw_password: Any) -> bool:
    """
    `AbstractBaseUser.acheck_password`, which hashes the password again, on the event loop, when the settings changed.
    """

    async def setter(raw_password: Any) -> None:
        await _set_password(self, raw_password)
        # Password hash upgrades shouldn't be considered password changes.
        self._password = None
        await self.asave(update_fields=["password"])

    return await _acheck(raw_password, self.password, setter)


async def _acreate_user(self: Any, username: Any, email: Any, password: Any, **extra_fields: Any) -> Any:
    """
    `UserManager._acreate_user`, which hashes the password while it makes the user, on the event loop.

    Here, the user is made without a password, then given it. A manager that makes users in its own way does all of it,
    in the thread of the request.
    """
    if is_own(self._create_user_object):
        user = self._create_user_object(username, email, None, **extra_fields)
        user.password = await _hash(hashers.make_password, password)
    else:
        user = await sync_to_async(self._create_user_object)(username, email, password, **extra_fields)
    await user.asave(using=self._db)
    return user


async def _acheck_or_hash(user: Any, password: Any) -> bool | None:
    """
    `acheck_password_with_timing_attack_mitigation`, of Django 6.1.

    It hashes the password of a user that does not exist too, so that the time does not tell who has an account. In
    the same threads: a login waits for its turn as long in both cases.
    """
    from django.contrib.auth import get_user_model

    if user is None:
        await _set_password(get_user_model()(), password)
        return None
    return bool(await user.acheck_password(password))


async def _aauthenticate(self: Any, request: Any, username: Any = None, password: Any = None, **kwargs: Any) -> Any:
    """`ModelBackend.aauthenticate` of Django 6.1, for those before: they hash for unknown users on the event loop."""
    from django.contrib.auth.backends import UserModel

    model: Any = UserModel
    if username is None:
        username = kwargs.get(model.USERNAME_FIELD)
    if username is None or password is None:
        return None
    try:
        user = await model._default_manager.aget_by_natural_key(username)
    except model.DoesNotExist:
        user = None
    return user if await _acheck_or_hash(user, password) and self.user_can_authenticate(user) else None


def _loaded() -> None:
    """What needs the models."""
    from django.contrib.auth import backends, base_user, models

    user: Any = base_user.AbstractBaseUser
    manager: Any = models.UserManager
    named: Any = base_user
    login: Any = backends
    user.acheck_password = _acheck_password
    manager._acreate_user = _acreate_user
    named.acheck_password = _acheck
    if _LOGIN_BLOCKS:
        login.ModelBackend.aauthenticate = _aauthenticate
    else:
        login.acheck_password_with_timing_attack_mitigation = _acheck_or_hash


def _ready_too(self: Any) -> None:
    """`AuthConfig.ready`: the models are there from then on."""
    _ready(self)
    _loaded()


def apply() -> None:
    module: Any = hashers
    module.acheck_password = _acheck
    config: Any = AuthConfig
    config.ready = _ready_too
    if apps.ready and apps.is_installed("django.contrib.auth"):
        _loaded()
