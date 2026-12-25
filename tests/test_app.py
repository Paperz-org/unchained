"""`Unchained` itself. There is one per process: each test runs a file in its own."""

import json
from pathlib import Path
from textwrap import dedent
from typing import Any

import pytest

from tests.servers import UNCHAINED, ok, run, serving


def write(folder: Path, source: str, name: str = "main.py") -> Path:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dedent(source))
    return folder


def probe(folder: Path, code: str, **env: str) -> Any:
    """What `code` leaves in `result`, run next to main.py."""
    return json.loads(ok("python", "-c", f"{dedent(code)}\nimport json; print(json.dumps(result))", cwd=folder, **env))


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
        result = [TestClient(app.api).get("/").json(), settings.TIME_ZONE]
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


def test_unknown_names_are_errors() -> None:
    import unchained

    with pytest.raises(AttributeError, match="no attribute 'Chained'"):
        _ = unchained.Chained


def test_authentication_from_unchained(tmp_path: Path) -> None:
    write(
        tmp_path,
        """
        from unchained import API, Unchained
        from unchained.security import HttpBearer

        class Token(HttpBearer):
            def authenticate(self, request, token):
                return token == "secret"

        app = Unchained(api=API(auth=Token()))

        @app.get("/")
        def view() -> int:
            return 1
        """,
    )
    ask = """
        from main import app
        from unchained.testing import TestClient
        get = TestClient(app.api).get
        result = [get("/", headers={"Authorization": f"Bearer {token}"}).status_code for token in ("secret", "?")]
    """
    assert probe(tmp_path, ask) == [200, 401]


def test_session_authentication_with_a_renamed_cookie(tmp_path: Path) -> None:
    write(
        tmp_path,
        """
        from unchained import API, Request, Unchained
        from unchained.security import django_auth

        app = Unchained(
            api=API(auth=django_auth), SESSION_COOKIE_NAME="mine", ALLOWED_HOSTS=["*"],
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


@pytest.mark.parametrize(
    "files, args, expected",
    [
        ({}, ["run"], ["run", "main.py"]),
        ({}, ["run", "0:80"], ["run", "main.py", "0:80"]),
        ({}, ["run", "shop.py"], ["run", "shop.py"]),
        ({}, ["run", "shop.py:site"], ["run", "shop.py:site"]),
        ({}, ["manage", "migrate"], ["manage", "main.py", "migrate"]),
        ({}, ["run", "--help"], ["run", "--help"]),
        ({}, ["--version"], ["--version"]),
        ({}, [], []),
        ({"pyproject.toml": "[project]\nname = 'x'"}, ["run"], ["run", "main.py"]),
        ({"pyproject.toml": "[tool.unchained]\napp = 'src/a.py'"}, ["run"], ["run", "src/a.py"]),
    ],
)
def test_the_app_is_found(
    files: dict[str, str], args: list[str], expected: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unchained.cli import complete

    for name, content in files.items():
        (tmp_path / name).write_text(content)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("UNCHAINED_APP", raising=False)
    assert complete(args) == expected


def test_the_app_can_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from unchained.cli import complete

    monkeypatch.setenv("UNCHAINED_APP", "other.py")
    assert complete(["run"]) == ["run", "other.py"]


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
            assert TestClient(app.api).post("/things/", json={"name": "a"}).status_code == 201
            assert Thing.objects.get().name == "a"
        """,
        "test_things.py",
    )
    ok(UNCHAINED, "manage", "makemigrations", "main", cwd=tmp_path)
    assert "1 passed" in ok("pytest", "-q", "-p", "no:cacheprovider", cwd=tmp_path)


# conversion


def convert(folder: Path, **env: str) -> tuple[Path, str]:
    output = ok(UNCHAINED, "convert", "out", "--name", "site_", cwd=folder, **env)
    return folder / "out", output


def test_convert_what_the_shop_does_not_have(tmp_path: Path) -> None:
    write(tmp_path, "def shout(text: str) -> str:\n    return text.upper()\n", "tools.py")
    write(
        tmp_path,
        """
        import datetime as dt
        import unchained
        from unchained import Depends
        import tools

        def middleware(default):
            return default

        host = "localhost"
        hosts = [host]
        all_hosts = [*hosts, "example.com"]

        app: unchained.Unchained = unchained.Unchained(
            MIDDLEWARE=middleware, USE_TZ=False, ALLOWED_HOSTS=all_hosts
        )

        # who is asking
        def name(name: str = "é") -> str:
            return app_name(name)

        def app_name(text: str) -> str:
            return tools.shout(text)

        @app.lifespan
        def lifespan():
            yield

        @app.api.get("/é")
        def old_style(name: str = Depends(name)) -> list[str]:
            return [name, str(dt.date(2020, 1, 1))]

        print("starting")

        if __name__ == "__main__":
            app.run()
        """,
    )
    project, output = convert(tmp_path)
    assert output.count("Not converted") == 1 and 'print("starting")' in output
    api = (project / "site_" / "main" / "api.py").read_text()
    assert "# who is asking\ndef name(" in api
    assert api.index("def name(") < api.index("def app_name(") < api.index("def lifespan(")
    settings = (project / "site_" / "settings.py").read_text()
    assert "MIDDLEWARE = middleware(" in settings and "USE_TZ = False" in settings
    answer = """
        import django; django.setup()
        from django.test import Client
        client = Client(SERVER_NAME="localhost")
        from site_ import asgi
        result = client.get("/api/é").json()
    """
    assert probe(project, answer, DJANGO_SETTINGS_MODULE="site_.settings") == ["É", "2020-01-01"]


def test_convert_a_file_without_an_api(tmp_path: Path) -> None:
    write(
        tmp_path,
        """
        from unchained import Unchained
        app = Unchained()

        @app.route("/")
        def home(request):
            return "hello"
        """,
    )
    project, _ = convert(tmp_path)
    assert not (project / "site_" / "main" / "api.py").exists()
    ok("python", "manage.py", "check", cwd=project)

    again = run(UNCHAINED, "convert", "out", "--name", "site_", cwd=tmp_path)
    assert again.returncode and "already exists" in again.stdout + again.stderr


def test_convert_routes_with_regular_expressions(tmp_path: Path) -> None:
    write(
        tmp_path,
        """
        from unchained import Unchained
        app = Unchained()

        @app.route("^a+$", re=True)
        def page(request):
            return "page"

        @app.get("/")
        def view() -> int:
            return 1
        """,
    )
    project, _ = convert(tmp_path)
    answers = """
        import django; django.setup()
        from django.test import Client
        client = Client(SERVER_NAME="localhost")
        result = [client.get(url).content.decode() for url in ("/aaa", "/api/")]
    """
    assert probe(project, answers, DJANGO_SETTINGS_MODULE="site_.settings") == ["page", "1"]


def test_convert_refuses_what_a_project_cannot_do(tmp_path: Path) -> None:
    write(
        tmp_path,
        """
        from unchained import Unchained
        app = Unchained()

        @app.get("/")
        def view() -> str:
            return settings()

        def settings() -> str:
            return app.settings.TIME_ZONE
        """,
    )
    refused = run(UNCHAINED, "convert", "out", "--name", "site_", cwd=tmp_path)
    assert refused.returncode and "use django.conf.settings" in refused.stdout + refused.stderr
