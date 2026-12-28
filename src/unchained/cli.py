"""
The `unchained` command.

Every command takes the app first, as `main:app` or `main.py`. Without it: `UNCHAINED_APP_PATH`,
then `app_path` under `[tool.unchained]` in pyproject.toml, then main.py.
"""

import os
import sys
import tomllib
from importlib.metadata import version as installed_version
from pathlib import Path
from typing import Any

import click
from nanodjango import commands as nanodjango

from .app import Unchained

App = Unchained[Any, Any]
GROUPS = {"migrations"}
NO_APP = {"version"}

app_argument = click.argument("app", callback=nanodjango.load_app)


def default_app() -> str:
    pyproject = Path("pyproject.toml")
    tools = tomllib.loads(pyproject.read_text()).get("tool", {}) if pyproject.exists() else {}
    return os.environ.get("UNCHAINED_APP_PATH") or tools.get("unchained", {}).get("app_path", "main.py")


def _is_app(word: str) -> bool:
    """`main.py`, `main.py:app` or `main:app`, but not `localhost:8000`."""
    module, _, name = word.partition(":")
    return module.endswith(".py") or name.isidentifier()


def complete(args: list[str]) -> list[str]:
    """The arguments with the app, if it was left out."""
    size = 2 if args[:1] and args[0] in GROUPS else 1
    command, rest = args[:size], args[size:]
    known = len(command) == size and not command[-1].startswith("-") and command[0] not in NO_APP
    if not known or "--help" in rest[:1] or (rest and _is_app(rest[0])):
        return args
    return [*command, default_app(), *rest]


@click.group()
def cli() -> None:
    """Django's engine with FastAPI's interface."""


cli.add_command(nanodjango.run)
cli.add_command(nanodjango.manage)


@cli.command()
@app_argument
@click.option("--host", "-h", default="127.0.0.1", show_default=True)
@click.option("--port", "-p", default=8000, show_default=True)
@click.option("--reload/--no-reload", default=True, show_default=True)
def start(app: App, host: str, port: int, reload: bool) -> None:
    """Start the development server, and nothing else: `run` also migrates and creates an admin."""
    import uvicorn

    folder = str(app.app_path.parent)
    target = f"{app.app_name}:{app.instance_name}._asgi_dev"
    uvicorn.run(target, host=host, port=port, reload=reload, interface="asgi3", app_dir=folder)


@cli.command()
@app_argument
@click.argument("host", default="", metavar="[HOST:PORT]")
def serve(app: App, host: str) -> None:
    """Start the production server. The migrations are yours to apply before, with `migrations apply`."""
    app.serve(host)


@cli.group()
def migrations() -> None:
    """Create, apply and show the migrations."""


@migrations.command()
@app_argument
@click.argument("name", required=False)
def create(app: App, name: str | None) -> None:
    """Write the migrations for what changed in the models, called NAME if given."""
    from django.apps import apps

    options = ["--name", name] if name else []
    if apps.get_app_config(app.app_name).models:  # Django skips an app without migrations unless it is named
        app.manage(["makemigrations", app.app_name, *options])
    app.manage(["makemigrations", *options])


@migrations.command()
@app_argument
@click.argument("app_label", required=False)
@click.argument("migration_name", required=False)
def apply(app: App, app_label: str | None, migration_name: str | None) -> None:
    """Bring the database to the last migration, or to MIGRATION_NAME."""
    app.manage(["migrate", *filter(None, [app_label, migration_name])])


@migrations.command()
@app_argument
@click.argument("app_label", required=False)
def show(app: App, app_label: str | None) -> None:
    """List the migrations, and which ones are applied."""
    app.manage(["showmigrations", *filter(None, [app_label])])


@cli.command()
@app_argument
@click.argument("username", required=False)
@click.argument("email", required=False)
@click.option("--noinput", is_flag=True, help="Ask nothing; the password is $DJANGO_SUPERUSER_PASSWORD.")
def createsuperuser(app: App, username: str | None, email: str | None, noinput: bool) -> None:
    """Create an account for the admin."""
    options = [
        *(["--username", username] if username else []),
        *(["--email", email] if email else []),
        *(["--noinput"] if noinput else []),
    ]
    app.manage(["createsuperuser", *options])


@cli.command()
@app_argument
def shell(app: App) -> None:
    """Open a Python shell, with the models."""
    app.manage(["shell"])


@cli.command()
@app_argument
def collectstatic(app: App) -> None:
    """Gather the static files."""
    app.manage(["collectstatic", "--noinput", "--clear"])


@cli.command()
def version() -> None:
    """Show the version."""
    click.echo(f"Unchained version: {installed_version('unchained')}")


def main() -> None:
    sys.path.insert(0, "")
    cli(args=complete(sys.argv[1:]), prog_name="unchained", obj={})
