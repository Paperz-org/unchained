"""
Async code hashes passwords in a thread, where the other requests do not wait for it.

A hash is slow on purpose. Django 6.1 has a thread for the login, not for the rest.
"""

from typing import Any

import django
from asgiref.sync import sync_to_async
from django.apps import apps
from django.contrib.auth import hashers
from django.contrib.auth.apps import AuthConfig

_LOGIN_BLOCKS = django.VERSION < (6, 1)

_ready: Any = AuthConfig.ready


async def _in_thread(function: Any, *args: Any, **kwargs: Any) -> Any:
    """In any thread: as Django does, since nothing there uses the database."""
    return await sync_to_async(function, thread_sensitive=False)(*args, **kwargs)


async def _acheck(password: Any, encoded: Any, setter: Any = None, preferred: Any = "default") -> bool:
    """That of Django 6.1."""
    is_correct, must_update = await _in_thread(hashers.verify_password, password, encoded, preferred=preferred)
    if setter and is_correct and must_update:
        await setter(password)
    return bool(is_correct)


async def _acheck_password(self: Any, raw_password: Any) -> bool:
    """`AbstractBaseUser.acheck_password`, which hashes the password again when the settings changed."""

    async def setter(raw_password: Any) -> None:
        await _in_thread(self.set_password, raw_password)
        # Password hash upgrades shouldn't be considered password changes.
        self._password = None
        await self.asave(update_fields=["password"])

    return await hashers.acheck_password(raw_password, self.password, setter)


async def _acreate_user(self: Any, username: Any, email: Any, password: Any, **extra_fields: Any) -> Any:
    """`UserManager._acreate_user`. In the thread of the request: a manager may do more there."""
    user = await sync_to_async(self._create_user_object)(username, email, password, **extra_fields)
    await user.asave(using=self._db)
    return user


async def _aauthenticate(self: Any, request: Any, username: Any = None, password: Any = None, **kwargs: Any) -> Any:
    """`ModelBackend.aauthenticate`, which also hashes the password of a user that does not exist."""
    from django.contrib.auth.backends import UserModel

    model: Any = UserModel
    if username is None:
        username = kwargs.get(model.USERNAME_FIELD)
    if username is None or password is None:
        return None
    try:
        user = await model._default_manager.aget_by_natural_key(username)
    except model.DoesNotExist:
        await _in_thread(model().set_password, password)
        return None
    return user if await user.acheck_password(password) and self.user_can_authenticate(user) else None


def _loaded() -> None:
    """What needs the models."""
    from django.contrib.auth import base_user, models

    user: Any = base_user.AbstractBaseUser
    manager: Any = models.UserManager
    user.acheck_password = _acheck_password
    manager._acreate_user = _acreate_user
    if _LOGIN_BLOCKS:
        from django.contrib.auth.backends import ModelBackend

        named: Any = base_user
        backend: Any = ModelBackend
        named.acheck_password = _acheck
        backend.aauthenticate = _aauthenticate


def _ready_too(self: Any) -> None:
    _ready(self)
    _loaded()


def apply() -> None:
    if _LOGIN_BLOCKS:
        module: Any = hashers
        module.acheck_password = _acheck
    config: Any = AuthConfig
    config.ready = _ready_too
    if apps.ready and apps.is_installed("django.contrib.auth"):
        _loaded()
