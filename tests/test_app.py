"""`Unchained` itself. There is one per process: each test runs a file in its own."""

import time
from pathlib import Path

import pytest

from tests.servers import STUCK, UNCHAINED, ok, probe, run, serving, write


def test_the_import_order_nobody_has_to_know_about(tmp_path: Path) -> None:
    app = "from django.db import models\n{}\nclass Thing(models.Model):\n    name = models.TextField()\n"

    # ninja refuses to be imported before the app exists
    write(tmp_path, app.format("from ninja import Schema\nfrom nanodjango import Django\napp = Django()"))
    assert "ImproperlyConfigured" in run("python", "-c", "import main", cwd=tmp_path).stderr

    write(tmp_path, app.format("from unchained import Schema, Unchained\napp = Unchained()"))
    ok("python", "-c", "import main", cwd=tmp_path)


def test_the_settings_of_the_app_reach_ninja(tmp_path: Path) -> None:
    write(
        tmp_path,
        """
        from unchained import Unchained, paginate
        app = Unchained(NINJA_PAGINATION_PER_PAGE=2, TIME_ZONE="Europe/Paris")

        @app.get("/")
        @paginate
        def numbers() -> list[int]:
            return [1, 2, 3]
        """,
    )
    assert probe(
        tmp_path,
        """
        from main import app
        from django.conf import settings
        from unchained.testing import TestClient
        result = [TestClient(app).get("/").json(), settings.TIME_ZONE]
        """,
    ) == [{"items": [1, 2], "count": 3}, "Europe/Paris"]


def test_in_a_regular_project_nanodjango_is_not_even_imported(tmp_path: Path) -> None:
    write(tmp_path, "SECRET_KEY = 'x'\nNINJA_PAGINATION_PER_PAGE = 3\n", "project_settings.py")
    assert probe(
        tmp_path,
        """
        import sys, unchained
        from django.conf import settings
        from ninja.conf import settings as ninja_settings
        result = ["nanodjango" in sys.modules, settings.SECRET_KEY, ninja_settings.PAGINATION_PER_PAGE]
        """,
        DJANGO_SETTINGS_MODULE="project_settings",
    ) == [False, "x", 3]


def test_a_server_loads_no_code_formatter(tmp_path: Path) -> None:
    """nanodjango needs one to write the project of its `convert`."""
    write(tmp_path, "from unchained import Unchained\n\napp = Unchained()")
    script = """
    import sys, main
    main.app._pre_xsgi()
    result = [name for name in ("black", "isort", "nanodjango.convert") if name in sys.modules]
    """
    assert probe(tmp_path, script) == []


def test_a_plugin_of_nanodjango_is_loaded_with_its_package(tmp_path: Path) -> None:
    write(tmp_path, "__version__ = '4'", "django_distill/__init__.py")
    write(tmp_path, "from unchained import Unchained\n\napp = Unchained()")
    script = """
    import sys, main
    from django.conf import settings
    names = ("django_distill", "django_browser_reload")
    result = [hasattr(sys.modules[f"nanodjango.contrib.{name}"], "django_pre_setup") for name in names]
    result.append("django_distill" in settings.INSTALLED_APPS)
    """
    assert probe(tmp_path, script) == [True, False, True]


def test_unknown_names_are_errors() -> None:
    import unchained

    with pytest.raises(AttributeError, match="no attribute 'Chained'"):
        _ = unchained.Chained


def test_authentication_from_unchained(tmp_path: Path) -> None:
    write(
        tmp_path,
        """
        from unchained import Unchained
        from unchained.security import HttpBearer

        class Token(HttpBearer):
            def authenticate(self, request, token):
                return token == "secret"

        app = Unchained(auth=Token())

        @app.get("/")
        def view() -> int:
            return 1
        """,
    )
    ask = """
        from main import app
        from unchained.testing import TestClient
        get = TestClient(app).get
        result = [get("/", headers={"Authorization": f"Bearer {token}"}).status_code for token in ("secret", "?")]
    """
    assert probe(tmp_path, ask) == [200, 401]


def test_session_authentication_with_a_renamed_cookie(tmp_path: Path) -> None:
    write(
        tmp_path,
        """
        from unchained import Request, Unchained
        from unchained.security import django_auth

        app = Unchained(
            auth=django_auth, SESSION_COOKIE_NAME="mine", ALLOWED_HOSTS=["*"],
            SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies", ADMIN_URL="admin/",
        )

        @app.get("/")
        def view(request: Request) -> str:
            return request.user.username
        """,
    )
    ok(UNCHAINED, "manage", "migrate", cwd=tmp_path)
    (tmp_path / "ask.py").write_text(
        "from django.contrib.auth.models import User\n"
        "from django.test import Client\n"
        "client = Client()\n"
        "before = client.get('/api/').status_code\n"
        "client.force_login(User.objects.create(username='ann'))\n"
        "print(before, client.get('/api/').json(), [*client.cookies])\n"
    )
    assert "401 ann ['mine']" in ok(UNCHAINED, "manage", "shell", "-c", "import ask", cwd=tmp_path)


def test_options_of_the_api(tmp_path: Path) -> None:
    write(tmp_path, 'from unchained import Unchained\napp = Unchained(title="Shop", version="2")')
    assert probe(tmp_path, "from main import app; result = [app.title, app.version]") == ["Shop", "2"]


def test_the_admin_the_theme_and_the_docs_page(tmp_path: Path) -> None:
    write(tmp_path, "from unchained import Unchained\napp = Unchained()")
    with serving(UNCHAINED, "run", "127.0.0.1:PORT", cwd=tmp_path) as client:
        assert "jazzmin" in client.get("/admin/login/").text
        page = client.get("/api/docs")
        assert page.status_code == 200 and "theme-toggle" in page.text

    plain = "INSTALLED_APPS=lambda apps: [app for app in apps if app != 'jazzmin']"
    write(tmp_path, f"from unchained import Unchained\napp = Unchained({plain})")
    look = """
        from main import app
        result = "jazzmin" in app.settings.django.INSTALLED_APPS, "django.contrib.admin" in app.settings.INSTALLED_APPS
    """
    assert probe(tmp_path, look) == [False, True]


def test_the_admin_of_models_from_elsewhere(tmp_path: Path) -> None:
    write(
        tmp_path,
        """
        from django.db import models
        from unchained import Unchained

        app = Unchained()

        from django.contrib.auth.models import Group, Permission
        from django.contrib.sessions.models import Session

        @app.admin(list_display=["name"])
        class A(models.Model):
            name = models.TextField()

        @app.admin
        class B(models.Model): ...

        app.admin.register([Permission, Session], search_fields=["pk"])
        app.admin.unregister(Group)
        """,
    )
    look = """
        from main import A, app
        from django.contrib import admin
        names = {model.__name__ for model in admin.site._registry}
        result = [sorted(names), admin.site._registry[A].list_display, len(app.admin.get_urls()) > 5]
        """
    assert probe(tmp_path, look) == [["A", "B", "Permission", "Session", "User"], ["name"], True]


def test_production_needs_a_secret_key(tmp_path: Path) -> None:
    write(tmp_path, "from unchained import Unchained\napp = Unchained()\n")
    refused = run(UNCHAINED, "serve", cwd=tmp_path, DJANGO_SECRET_KEY="not-a-secret")
    assert refused.returncode and "Set DJANGO_SECRET_KEY" in refused.stderr
    ok(UNCHAINED, "manage", "check", cwd=tmp_path, DJANGO_SECRET_KEY="not-a-secret")

    # any other server
    asked = 'import main; main.app({"REQUEST_METHOD": "GET", "PATH_INFO": "/"}, print)'
    refused = run("python", "-c", asked, cwd=tmp_path, DJANGO_SECRET_KEY="not-a-secret")
    assert "Set DJANGO_SECRET_KEY" in refused.stderr


def test_django_is_set_up_once_not_at_each_request(tmp_path: Path) -> None:
    write(
        tmp_path,
        """
        from unchained import Unchained
        app = Unchained(MIDDLEWARE=["main.middleware"])
        created = []

        def middleware(get_response):
            created.append(1)
            return get_response

        @app.get("/")
        def view() -> int:
            return len(created)
        """,
    )
    count = """
        import sys
        from wsgiref.util import setup_testing_defaults
        import main

        def ask():
            environ = {"PATH_INFO": "/api/"}
            setup_testing_defaults(environ)
            return b"".join(main.app(environ, lambda *_: None)).decode()

        result = [ask(), ask()]
    """
    assert probe(tmp_path, count) == ["1", "1"]


def test_run_as_a_script_and_reload(tmp_path: Path) -> None:
    source = """
        import sys
        from unchained import Unchained
        app = Unchained()

        @app.get("/")
        def view() -> str:
            return "sync"

        if __name__ == "__main__":
            app.run(sys.argv[1])
        """
    write(tmp_path, source)
    with serving("python", "main.py", "127.0.0.1:PORT", cwd=tmp_path) as client:
        assert client.get("/api/").json() == "sync"


def test_pytest_with_a_single_file(tmp_path: Path) -> None:
    "as written in docs/testing.md"
    write(
        tmp_path,
        """
        from django.db import models
        from unchained import Unchained
        app = Unchained()

        class Thing(models.Model):
            name = models.TextField()

        app.crud(Thing)
        """,
    )
    write(tmp_path, "import main\n", "conftest.py")
    write(
        tmp_path,
        """
        import pytest
        from main import Thing, app
        from unchained.testing import TestClient

        @pytest.mark.django_db
        def test_things():
            assert TestClient(app).post("/things/", json={"name": "a"}).status_code == 201
            assert Thing.objects.get().name == "a"
        """,
        "test_things.py",
    )
    ok(UNCHAINED, "manage", "makemigrations", "main", cwd=tmp_path)
    assert "1 passed" in ok("pytest", "-q", "-p", "no:cacheprovider", cwd=tmp_path)


def test_a_process_slow_to_start_is_left_the_time(tmp_path: Path) -> None:
    write(tmp_path, "from unchained import Unchained\n\napp = Unchained(ALLOWED_HOSTS=['*'])")
    # what a small machine does: uvicorn alone takes a process for dead after 5 seconds, and starts it again forever
    slow = """
        import sys
        import time

        if "--multiprocessing-fork" in sys.orig_argv:
            time.sleep(7)
        """
    write(tmp_path / "slow", slow, "sitecustomize.py")
    extra = {"WEB_CONCURRENCY": "2", "PYTHONPATH": str(tmp_path / "slow")}
    with serving(UNCHAINED, "serve", "127.0.0.1:PORT", cwd=tmp_path, **extra):
        [log] = tmp_path.glob("server-*.log")
        assert "died" not in log.read_text()


def test_production_leaves_the_database_alone(tmp_path: Path) -> None:
    source = """
        from django.db import models
        from unchained import Unchained

        app = Unchained(ALLOWED_HOSTS=["*"])

        class Thing(models.Model):
            name = models.TextField()

        @app.get("/")
        def count() -> int:
            return Thing.objects.count()

        if __name__ == "__main__":
            app.serve()
        """
    write(tmp_path, source)
    commands = [(UNCHAINED, "serve", "127.0.0.1:PORT"), ("python", "main.py", "127.0.0.1:PORT")]
    tables = "import main; from django.db import connection; result = connection.introspection.table_names()"

    def said() -> str:
        [log] = tmp_path.glob("server-*.log")
        text = log.read_text()
        log.unlink()
        return text

    for command in commands:
        with serving(*command, cwd=tmp_path) as client:
            assert client.get("/api/").status_code == 500
            assert client.get("/static/admin/css/base.css").status_code == 200
        assert not (tmp_path / "migrations").exists() and probe(tmp_path, tables) == []
        assert "Migrations to apply, with `unchained migrations apply`: " in said()

    ok(UNCHAINED, "migrations", "create", cwd=tmp_path)
    ok(UNCHAINED, "migrations", "apply", cwd=tmp_path)
    users = "import main; from django.contrib.auth.models import User; result = User.objects.count()"
    for command in commands:
        with serving(*command, cwd=tmp_path) as client:
            assert client.get("/api/").json() == 0
        assert probe(tmp_path, users) == 0
        assert "igrations" not in said()


def test_production_starts_before_its_database(tmp_path: Path) -> None:
    away = "{'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': 'not/there/db.sqlite3'}}"
    write(tmp_path, f"from unchained import Unchained\n\napp = Unchained(ALLOWED_HOSTS=['*'], DATABASES={away})")
    with serving(UNCHAINED, "serve", "127.0.0.1:PORT", cwd=tmp_path) as client:
        assert client.get("/api/docs").status_code == 200
        [log] = tmp_path.glob("server-*.log")
        assert "The migrations can't be checked: unable to open database file" in log.read_text()


@pytest.mark.parametrize("kind", ["def", "async def"])
def test_production_has_one_server_whatever_the_views(tmp_path: Path, kind: str) -> None:
    source = f"""
        import os
        from unchained import Unchained

        app = Unchained(ALLOWED_HOSTS=["*"])

        @app.get("/pid")
        {kind} pid() -> int:
            return os.getpid()
        """
    write(tmp_path, source)
    with serving(UNCHAINED, "serve", "127.0.0.1:PORT", cwd=tmp_path, WEB_CONCURRENCY="2") as client:
        found = client.get("/api/pid")
        assert found.headers["server"] == "uvicorn"
        [log] = tmp_path.glob("server-*.log")
        deadline = time.monotonic() + STUCK
        while log.read_text().count("Application startup complete") < 2:  # one for each process
            assert time.monotonic() < deadline, log.read_text()
            time.sleep(0.01)
