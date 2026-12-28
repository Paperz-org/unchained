"""Django's ORM on async drivers. Needs servers: POSTGRESQL and MYSQL are their `user@host:port`."""

import os
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import psycopg
import pymysql
import pytest

import unchained

from .servers import ok, probe, serving, write

ROOT = Path(__file__).parent.parent


def address(engine: str) -> dict[str, Any]:
    """What DATABASES says of it. A process of pytest has a test database of its own."""
    test = {"NAME": f"test_unchained_{os.environ.get('PYTEST_XDIST_WORKER', '')}{os.getpid()}"}
    if engine == "sqlite3":
        return {"NAME": ":memory:", "TEST": {"NAME": f"/tmp/{test['NAME']}.sqlite3"}}
    user, _, server = os.environ[engine.upper()].partition("@")
    host, _, port = server.partition(":")
    name = "postgres" if engine == "postgresql" else "mysql"
    return {"NAME": name, "USER": user, "PASSWORD": "", "HOST": host, "PORT": port, "TEST": test}


def server(engine: str) -> dict[str, str]:
    if engine == "sqlite3":
        return {}
    if engine.upper() not in os.environ and "CI" not in os.environ:
        pytest.skip(f"no {engine.upper()} server given")
    return {engine.upper(): os.environ[engine.upper()]}


@pytest.mark.parametrize(
    ("engine", "driver"),
    [("postgresql", "asyncpg"), ("postgresql", "psycopg"), ("mysql", "aiomysql"), ("sqlite3", "none")],
)
def test_with_each_engine(engine: str, driver: str) -> None:
    if driver == "asyncpg":
        pytest.importorskip("asyncpg")
    options = ("-p", "no:django", "-p", "no:xdist", "-o", "addopts=", "-q")
    ok("python", "-m", "pytest", *options, "tests/asyncdb", cwd=ROOT, DATABASE=engine, DRIVER=driver, **server(engine))


def test_it_needs_nothing_of_unchained(tmp_path: Path) -> None:
    (tmp_path / "asyncdb").symlink_to(Path(unchained.__file__).parent / "asyncdb")
    code = """
        import asyncio, sys
        sys.modules["unchained"] = None

        import django
        from django.conf import settings

        database = {"ENGINE": "asyncdb.postgresql"}
        settings.configure(INSTALLED_APPS=["asyncdb"], DATABASES={"default": database, "lite": {
            "ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:",
        }})
        django.setup()
        from asyncdb import atomic, run_sync

        def ask():
            from django.db import connections
            with connections["lite"].cursor() as cursor:
                return cursor.execute("select 1").fetchone()

        async def main():
            async with atomic("lite"):
                return await run_sync(ask)

        result = asyncio.run(main())
    """
    assert probe(tmp_path, code) == [1]


APP = """
    import threading

    from django.db import models
    from unchained import Depends, Schema, Unchained, atomic, run_sync

    app = Unchained(ALLOWED_HOSTS=["*"], DATABASES={"default": <database>})


    class Note(models.Model):
        text = models.CharField(max_length=50, unique=True)

    class NoteOut(Schema):
        text: str


    async def one_transaction():
        async with atomic():
            yield


    @app.get("/notes")
    async def notes() -> list[NoteOut]:
        return Note.objects.order_by("text")


    @app.get("/sync")
    def sync() -> list[NoteOut]:
        return Note.objects.order_by("text")


    @app.post("/notes")
    async def add(text: str, _: None = Depends(one_transaction)) -> NoteOut:
        note = await Note.objects.acreate(text=text)
        if text == "bad":
            raise ValueError("bad")
        return note


    @app.get("/on-the-loop")
    async def on_the_loop() -> bool:
        return await run_sync(threading.get_ident) == threading.get_ident()
"""


@pytest.fixture(params=["postgresql", "mysql"])
def database(request: pytest.FixtureRequest) -> Iterator[dict[str, Any]]:
    """An empty one, dropped at the end, as the `DATABASES` of a regular Django project says it."""
    server(request.param)
    given = address(request.param)
    name = f"{given.pop('TEST')['NAME']}_app"
    where = {"host": given["HOST"], "port": int(given["PORT"]), "user": given["USER"], "autocommit": True}
    if request.param == "postgresql":
        admin: Any = psycopg.connect(dbname=given["NAME"], **where)
    else:
        admin = pymysql.connect(**where)
    with closing(admin):
        admin.cursor().execute(f"create database {name}")
        try:
            yield {**given, "NAME": name, "ENGINE": f"django.db.backends.{request.param}"}
        finally:
            admin.cursor().execute(f"drop database {name}")


def test_an_app_uses_the_async_driver_by_itself(tmp_path: Path, database: dict[str, Any]) -> None:
    write(tmp_path, APP.replace("<database>", repr(database)))
    engine = "import main; from django.db import connection; result = connection.settings_dict['ENGINE']"
    assert probe(tmp_path, engine) == database["ENGINE"].replace("django.db.backends", "unchained.asyncdb")

    ok("unchained", "migrations", "create", cwd=tmp_path)
    ok("unchained", "migrations", "apply", cwd=tmp_path)
    with serving("unchained", "serve", "127.0.0.1:PORT", cwd=tmp_path) as client:
        assert client.get("/api/notes").json() == []
        assert client.post("/api/notes?text=b").json() == {"text": "b"}
        assert client.post("/api/notes?text=bad").status_code == 500
        assert client.post("/api/notes?text=a").json() == {"text": "a"}
        assert client.get("/api/notes").json() == [{"text": "a"}, {"text": "b"}]
        assert client.get("/api/sync").json() == [{"text": "a"}, {"text": "b"}]
        assert client.get("/api/on-the-loop").json() is True
