"""The other requests go on while the password of one is hashed."""

import asyncio
import hashlib
import os
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from time import sleep
from typing import Any, ClassVar, cast

import django
import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth import aauthenticate
from django.contrib.auth import hashers as django_hashers
from django.contrib.auth.hashers import MD5PasswordHasher, identify_hasher, make_password
from django.contrib.auth.models import User

from tests.servers import STUCK, probe, write
from unchained._patches.django import passwords
from unchained._patches.django.passwords import _acreate_user

pytestmark = [pytest.mark.patches, pytest.mark.asyncio, pytest.mark.django_db(transaction=True)]


class Waiting(MD5PasswordHasher):
    """Waits for the event loop, which it would block for ever from there."""

    algorithm = "waiting"
    loop: asyncio.AbstractEventLoop | None = None
    hashed = 0

    def encode(self, password: str, salt: str) -> Any:
        if loop := type(self).loop:
            assert threading.get_ident() != getattr(loop, "_thread_id", None), "hashed on the event loop"
            alive = threading.Event()
            loop.call_soon_threadsafe(alive.set)
            assert alive.wait(STUCK)
            type(self).hashed += 1
        return super().encode(password, salt)


@pytest.fixture(autouse=True)
def hashers(settings: Any) -> Iterator[None]:
    settings.PASSWORD_HASHERS = [
        f"{__name__}.Waiting",
        "django.contrib.auth.hashers.MD5PasswordHasher",
    ]
    yield
    Waiting.loop, Waiting.hashed = None, 0


def from_now_on() -> None:
    """Passwords are not hashed on the loop of this test."""
    Waiting.loop, Waiting.hashed = asyncio.get_running_loop(), 0


async def test_it_is_in_place() -> None:
    manager: Any = type(User.objects)
    assert manager._acreate_user is _acreate_user


async def test_logging_in() -> None:
    await User.objects.acreate_user("ann", password="secret")
    from_now_on()
    assert await aauthenticate(username="ann", password="secret") == await User.objects.aget()
    assert Waiting.hashed == 1
    assert await aauthenticate(username="ann", password="wrong") is None
    assert Waiting.hashed == 2


async def test_a_user_who_does_not_exist_takes_as_long() -> None:
    from_now_on()
    assert await aauthenticate(username="nobody", password="secret") is None
    assert Waiting.hashed == 1
    assert await aauthenticate(username="nobody") is None
    assert await aauthenticate(password="secret") is None
    assert Waiting.hashed == 1


async def test_one_who_may_not_log_in() -> None:
    await User.objects.acreate_user("ann", password="secret", is_active=False)
    assert await aauthenticate(username="ann", password="secret") is None
    assert await cast(Any, aauthenticate)(**{User.USERNAME_FIELD: "ann"}, password="secret") is None


@pytest.mark.parametrize("make", ["acreate_user", "acreate_superuser"])
async def test_making_a_user(make: str) -> None:
    from_now_on()
    user = await getattr(User.objects, make)("ann", "Ann@EXAMPLE.com", "secret", first_name="Ann")
    assert Waiting.hashed == 1
    assert (user.pk, user.email, user.first_name) == ((await User.objects.aget()).pk, "Ann@example.com", "Ann")
    assert user.is_superuser is (make == "acreate_superuser")
    assert await user.acheck_password("secret")
    with pytest.raises(ValueError, match="username must be set"):
        await getattr(User.objects, make)("")


async def test_a_hash_that_is_too_old_is_made_again() -> None:
    user = await User.objects.acreate(username="ann", password=make_password("secret", hasher="md5"))
    from_now_on()
    assert await user.acheck_password("wrong") is False
    assert identify_hasher(user.password).algorithm == "md5"
    assert await user.acheck_password("secret") is True
    assert Waiting.hashed == 1
    stored = await User.objects.aget()
    assert identify_hasher(stored.password).algorithm == "waiting"
    assert stored.password == user.password
    assert vars(user)["_password"] is None


async def test_the_function_alone() -> None:
    encoded = make_password("secret")
    from_now_on()
    assert await django_hashers.acheck_password("secret", encoded) is True
    assert await django_hashers.acheck_password("wrong", encoded) is False
    assert await django_hashers.acheck_password(None, encoded) is False


async def test_python_goes_on_during_a_hash() -> None:
    """A thread would be of no use for a hash that keeps the interpreter for itself."""
    worker = threading.Thread(target=hashlib.pbkdf2_hmac, args=("sha256", b"secret", b"salt", 1_000_000))
    switch, turns = sys.getswitchinterval(), 0
    sys.setswitchinterval(STUCK)  # nothing is given back but on purpose
    try:
        worker.start()
        while worker.is_alive():
            sleep(0)  # noqa: ASYNC251 - to give the interpreter back
            turns += 1
    finally:
        sys.setswitchinterval(switch)
    assert turns > 10  # one or two, when it is kept


PROJECT = """
    from django.conf import settings

    settings.configure(INSTALLED_APPS={apps}, SECRET_KEY="x")
    import django
    {order}
    from django.contrib.auth import hashers
    result = [hashers.acheck_password.__module__]
    if {apps}:
        from django.contrib.auth.models import AbstractBaseUser, UserManager
        from django.contrib.auth import base_user
        from django.contrib.auth.backends import ModelBackend
        result += [
            base_user.acheck_password.__module__,
            AbstractBaseUser.acheck_password.__module__,
            UserManager._acreate_user.__module__,
            ModelBackend.aauthenticate.__module__,
        ]
    """
APPS = ["django.contrib.contenttypes", "django.contrib.auth"]
OURS = "unchained._patches.django.passwords"


@pytest.mark.parametrize("apps", [APPS, []])
@pytest.mark.parametrize("order", ["import unchained; django.setup()", "django.setup(); import unchained"])
async def test_whenever_unchained_is_imported(tmp_path: Path, apps: list[str], order: str) -> None:
    write(tmp_path, "")
    result = await asyncio.to_thread(probe, tmp_path, PROJECT.format(apps=apps, order=order))
    older = django.VERSION < (6, 1)
    backends = "django.contrib.auth.backends"
    expected = [OURS, OURS, OURS, OURS, OURS if older else backends]
    assert result == (expected if apps else expected[:1])


class Counting(Waiting):
    """Tells how many hashes go on at once, and in which threads."""

    algorithm = "counting"
    lock = threading.Lock()
    now = most = 0
    names: ClassVar[set[str]] = set()

    def encode(self, password: str, salt: str) -> Any:
        kind = type(self)
        with kind.lock:
            kind.now += 1
            kind.most = max(kind.most, kind.now)
            kind.names.add(threading.current_thread().name.rpartition("_")[0])
        try:
            return super().encode(password, salt)
        finally:
            with kind.lock:
                kind.now -= 1


async def test_as_many_hashes_at_once_as_processors(settings: Any) -> None:
    """Known or not, whoever asks waits for the same threads, and they are not those that others need."""
    settings.PASSWORD_HASHERS = [f"{__name__}.Counting"]
    await User.objects.acreate_user("ann", password="secret")
    Counting.most, Counting.names = 0, set()
    names = ["ann", "nobody"] * 40
    found = await asyncio.gather(*(aauthenticate(username=name, password="secret") for name in names))
    assert [bool(user) for user in found] == [name == "ann" for name in names]
    assert Counting.names == {"unchained-hash"}
    assert 0 < Counting.most <= passwords._threads()._max_workers <= (os.cpu_count() or 1)


@pytest.mark.parametrize("why", ["unknown", "too old"])
async def test_a_project_with_its_own_set_password(monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    """It may ask the database, which is for the thread of the request alone."""
    await User.objects.acreate(username="ann", password=make_password("secret", hasher="md5"))
    seen, plain = [], User.set_password

    def set_password(self: Any, raw_password: Any) -> None:
        seen.append((threading.get_ident(), User.objects.count()))
        plain(self, raw_password)

    monkeypatch.setattr(User, "set_password", set_password)
    found = await aauthenticate(username="ann" if why == "too old" else "nobody", password="secret")
    assert bool(found) is (why == "too old")
    assert seen == [(await sync_to_async(threading.get_ident)(), 1)]


async def test_a_manager_that_makes_users_in_its_own_way(monkeypatch: pytest.MonkeyPatch) -> None:
    manager: Any = type(User.objects)
    seen, plain = [], manager._create_user_object

    def create(self: Any, username: Any, email: Any, password: Any, **fields: Any) -> Any:
        seen.append((password, User.objects.count()))
        return plain(self, username, email, password, **fields)

    monkeypatch.setattr(manager, "_create_user_object", create)
    user = await User.objects.acreate_user("ann", password="secret")
    assert seen == [("secret", 0)]
    assert await user.acheck_password("secret")


async def test_no_password() -> None:
    user = await User.objects.acreate_user("ann")
    assert not user.has_usable_password()
