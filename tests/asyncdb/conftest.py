"""A Django project whose database is that of DATABASE: tests/test_asyncdb.py runs these with each engine."""

import os
from collections.abc import Iterator
from importlib.util import find_spec
from typing import Any

import django
import pytest
from django.conf import settings
from psycopg import IsolationLevel

ENGINES: dict[str, dict[str, Any]] = {
    "postgresql": {"ENGINE": "unchained.asyncdb.postgresql"},
    "mysql": {"ENGINE": "unchained.asyncdb.mysql"},
    # no driver to gain from: Django's threads, with the same interface
    "sqlite3": {"ENGINE": "django.db.backends.sqlite3", "OPTIONS": {"timeout": 20, "transaction_mode": "IMMEDIATE"}},
}


OTHER_OPTIONS = {"isolation_level": IsolationLevel.SERIALIZABLE, "server_side_binding": True}


def pytest_configure() -> None:
    from tests.test_asyncdb import address

    name = os.environ["DATABASE"]
    database: dict[str, Any] = {**address(name), **ENGINES[name]}
    if name != "sqlite3":
        database["OPTIONS"] = {"pool": {"max_size": 5, "timeout": 5}}
    if name == "postgresql":
        database["OPTIONS"]["driver"] = os.environ.get("DRIVER") or ("asyncpg" if find_spec("asyncpg") else "psycopg")
    other = {**database, "TEST": {"NAME": f"{database['TEST']['NAME']}_other"}, "CONN_HEALTH_CHECKS": True}
    if name == "postgresql":
        other["OPTIONS"] = {**OTHER_OPTIONS, **database["OPTIONS"]}
    settings.configure(
        DATABASES={"default": database, "other": other},
        INSTALLED_APPS=[
            "unchained.asyncdb",
            "django.contrib.contenttypes",
            "django.contrib.auth",
            *(["django.contrib.postgres"] if name == "postgresql" else []),
        ],
        USE_TZ=True,
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()


@pytest.fixture(scope="session")
def databases() -> Iterator[None]:
    """Made and dropped by Django: PostgreSQL refuses to drop one that still has a connection."""
    from django.db import connections

    names = {alias: connections[alias].settings_dict["NAME"] for alias in connections}
    for alias in connections:
        connections[alias].creation.create_test_db(verbosity=0, autoclobber=True, serialize=False)
    yield
    for alias in connections:
        connections[alias].creation.destroy_test_db(names[alias], verbosity=0)


@pytest.fixture(autouse=True)
def clean(databases: None) -> None:
    from django.contrib.auth.models import Group, User
    from django.db import connections

    for alias in connections:
        Group.objects.using(alias).all().delete()
        User.objects.using(alias).all().delete()
        connections[alias].close()
