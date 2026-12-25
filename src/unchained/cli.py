"""nanodjango's commands, without having to name the file every time."""

import os
import sys
import tomllib
from pathlib import Path

from nanodjango.commands import cli


def default_app() -> str:
    """`$UNCHAINED_APP`, or `app` under `[tool.unchained]` in pyproject.toml, or main.py."""
    pyproject = Path("pyproject.toml")
    tools = tomllib.loads(pyproject.read_text()).get("tool", {}) if pyproject.exists() else {}
    return os.environ.get("UNCHAINED_APP") or tools.get("unchained", {}).get("app", "main.py")


def complete(args: list[str]) -> list[str]:
    needs_app = args[:1] and args[0] in ("run", "serve", "manage", "convert") and "--help" not in args
    if needs_app and not (args[1:] and args[1].partition(":")[0].endswith(".py")):
        return [args[0], default_app(), *args[1:]]
    return args


def main() -> None:
    cli(args=complete(sys.argv[1:]), prog_name="unchained", obj={})
