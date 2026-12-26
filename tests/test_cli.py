import sys
from pathlib import Path

import pytest

from tests.servers import UNCHAINED, ok, run, serving, write

APP = """
    from django.db import models
    from unchained import Unchained

    app = Unchained(EXTRA_APPS=["shop"])

    class Thing(models.Model):
        name = models.TextField()

    @app.get("/")
    def view() -> int:
        return Thing.objects.count()
    """


@pytest.mark.parametrize(
    "files, args, expected",
    [
        ({}, ["run"], ["run", "main.py"]),
        ({}, ["run", "0:80"], ["run", "main.py", "0:80"]),
        ({}, ["run", "shop.py"], ["run", "shop.py"]),
        ({}, ["start", "shop:site"], ["start", "shop:site"]),
        ({}, ["start", "-p", "80"], ["start", "main.py", "-p", "80"]),
        ({}, ["manage", "migrate"], ["manage", "main.py", "migrate"]),
        ({}, ["migrations"], ["migrations"]),
        ({}, ["migrations", "--help"], ["migrations", "--help"]),
        ({}, ["migrations", "create"], ["migrations", "create", "main.py"]),
        ({}, ["migrations", "create", "add_name"], ["migrations", "create", "main.py", "add_name"]),
        ({}, ["migrations", "apply", "main:app", "shop"], ["migrations", "apply", "main:app", "shop"]),
        ({}, ["run", "--help"], ["run", "--help"]),
        ({}, ["--help"], ["--help"]),
        ({}, ["version"], ["version"]),
        ({}, [], []),
        ({"pyproject.toml": "[project]\nname = 'x'"}, ["run"], ["run", "main.py"]),
        ({"pyproject.toml": "[tool.unchained]\napp_path = 'src.a:app'"}, ["run"], ["run", "src.a:app"]),
    ],
)
def test_the_app_is_found(
    files: dict[str, str], args: list[str], expected: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sys.modules.pop("unchained.cli", None)
    for name, content in files.items():
        write(tmp_path, content, name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("UNCHAINED_APP_PATH", raising=False)
    from unchained.cli import complete

    assert complete(args) == expected
    monkeypatch.setenv("UNCHAINED_APP_PATH", "env:app")
    assert complete(["run"]) == ["run", "env:app"]


def test_migrations(tmp_path: Path) -> None:
    write(tmp_path, APP)
    write(tmp_path, "", "shop/__init__.py")
    write(tmp_path, "", "shop/migrations/__init__.py")
    model = "from django.db import models\nclass Item(models.Model):\n    name = models.TextField()\n"
    write(tmp_path, model, "shop/models.py")

    ok(UNCHAINED, "migrations", "create", "first", cwd=tmp_path)
    assert (tmp_path / "migrations" / "0001_first.py").exists()
    assert (tmp_path / "shop" / "migrations" / "0001_first.py").exists()
    ok(UNCHAINED, "migrations", "apply", "main:app", "main", "0001", cwd=tmp_path)
    shown = ok(UNCHAINED, "migrations", "show", cwd=tmp_path)
    assert shown.count("0001_first") == 2 and shown.count("[X] 0001_first") == 1
    ok(UNCHAINED, "migrations", "apply", cwd=tmp_path)
    assert "[X]" in ok(UNCHAINED, "migrations", "show", "shop", cwd=tmp_path)

    write(tmp_path, APP.replace("models.TextField()", "models.TextField(default='x')"))
    ok(UNCHAINED, "migrations", "create", cwd=tmp_path)
    assert len([*(tmp_path / "migrations").glob("0002*")]) == 1

    ok(UNCHAINED, "createsuperuser", "ann", "ann@example.com", "--noinput", cwd=tmp_path)
    code = "from django.contrib.auth.models import User; print(User.objects.get(is_superuser=True).email)"
    assert "ann@example.com" in ok(UNCHAINED, "manage", "shell", "-c", code, cwd=tmp_path)
    with serving(UNCHAINED, "start", "main:app", "--port", "PORT", cwd=tmp_path) as client:
        assert client.get("/api/").json() == 0


def test_an_app_without_models_needs_no_migrations(tmp_path: Path) -> None:
    write(tmp_path, "from unchained import Unchained\napp = Unchained()")
    assert "WARNINGS" not in ok(UNCHAINED, "migrations", "create", cwd=tmp_path)
    assert not (tmp_path / "migrations").exists()


def test_shell_static_files_and_version(tmp_path: Path) -> None:
    write(tmp_path, "from unchained import Unchained\napp = Unchained()")
    write(tmp_path, "body {}", "static/site.css")
    assert "WARNINGS" not in ok(UNCHAINED, "collectstatic", cwd=tmp_path)
    assert (tmp_path / "static-collected" / "site.css").exists()
    assert "Unchained version: " in ok(UNCHAINED, "version", cwd=tmp_path)
    ok(UNCHAINED, "shell", cwd=tmp_path)
    missing = run(UNCHAINED, "start", "nothing.py", cwd=tmp_path)
    assert missing.returncode and "nothing.py" in missing.stderr


def test_the_commands_are_ours(tmp_path: Path) -> None:
    write(tmp_path, "from unchained import Unchained\napp = Unchained()")
    for page in ("--help", "run --help", "serve --help", "manage --help", "start --help", "migrations --help"):
        text = ok(UNCHAINED, *page.split(), cwd=tmp_path)
        assert "nanodjango" not in text.lower(), page
