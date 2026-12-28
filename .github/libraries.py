"""Prints the libraries that unchained needs, without the versions it allows."""

import re
import tomllib
from itertools import chain
from pathlib import Path

project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
needed = [*project["dependencies"], *chain(*project["optional-dependencies"].values())]
names = {re.split(r"[<>=!~ ]", one)[0] for one in needed}
print(*sorted(name for name in names if not name.startswith("unchained")))
