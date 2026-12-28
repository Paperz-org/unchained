"""What unchained replaces in other libraries is what `_patches` lists, and nothing else."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import django
import pytest

from unchained import _patches

from .servers import probe, write

UNCHAINED = """
    from unchained import Unchained, paginate

    app = Unchained()

    @app.get("/numbers")
    @paginate
    def numbers(request) -> list[int]:
        return [1, 2]
    """

NANODJANGO = """
    from nanodjango import Django

    app = Django()

    from ninja.pagination import paginate

    @app.api.get("/numbers", response=list[int])
    @paginate
    def numbers(request):
        return [1, 2]
    """

LOADED = """
import sys
import uvicorn.logging
import main
main.app._pre_xsgi()
if "unchained" in sys.modules and main.app._application is None and sys.modules["unchained"]._patches.ARE_ON:
    import unchained._patches.django.handler
result = sorted(sys.modules)
"""

#: Imports the same modules of the libraries, looks at all they hold, then does the same as `LOADED`.
COMPARED = """
import sys
from importlib import import_module

from django.conf import settings
from django.utils.functional import empty

LIBRARIES = ("django", "ninja", "nanodjango", "asgiref", "pydantic", "pydantic_core", "sqlalchemy", "uvicorn")

settings.configure()
seen = {{}}
for name in {loaded}:
    if name.split(".")[0] in LIBRARIES:
        try:
            seen[name] = import_module(name)
        except Exception:
            pass  # models, which need the settings of the app
settings._wrapped = empty

def held():
    found = {{}}
    for name, module in seen.items():
        for key, value in [*vars(module).items()]:
            found[name + "." + key] = value
            if issubclass(type(value), type) and value.__module__ == name:  # `isinstance` wakes lazy objects
                found.update({{f"{{name}}.{{key}}.{{inside}}": one for inside, one in [*vars(value).items()]}})
    connections = seen["django.db"].connections
    found["django.db.connections._connections"] = connections._connections
    return found

before = held()
{then}
def is_new(name):
    # in a class: a module gets others while it is used
    return name not in before and issubclass(type(before.get(name.rpartition(".")[0])), type)

result = [name for name, value in held().items() if is_new(name) or value is not before.get(name, value)]
"""


def changed(folder: Path, app: str, switch: str = "1") -> set[str]:
    write(folder, app)
    loaded = probe(folder, LOADED, UNCHAINED_PATCHES=switch)
    then = "\n".join(line for line in LOADED.splitlines() if not line.startswith("result"))
    return set(probe(folder, COMPARED.format(loaded=loaded, then=then), UNCHAINED_PATCHES=switch))


def listed(*patches: _patches.Patch) -> set[str]:
    recent = django.VERSION >= (6, 1)
    return {name for patch in patches for name in (*patch.replaces, *(patch.recent if recent else patch.older))}


UNSEEN = {
    # replaced by a second app, or while a route is added
    *("nanodjango.app_meta._app_module", "nanodjango.app.urlpatterns", "nanodjango.contrib.django_ninja"),
    # it needs the models, too late to compare
    "django.contrib.contenttypes.fields.sync_to_async",
    # with PostgreSQL only
    *("django.db.models.lookups.In.process_rhs", "django.db.models.fields.AutoFieldMixin.get_db_prep_value"),
}


def test_the_list_is_complete(tmp_path: Path) -> None:
    with ThreadPoolExecutor() as pool:
        apps = [("without", NANODJANGO, "1"), ("off", UNCHAINED, "0"), ("on", UNCHAINED, "1")]
        without, off, on = pool.map(lambda one: changed(tmp_path / one[0], *one[1:]), apps)
    optional, needed = listed(*_patches.OPTIONAL, _patches.PAGINATION, _patches.SERVER), listed(*_patches.NEEDED)
    assert sorted((on - off) ^ optional) == []
    assert (off - without) ^ needed == UNSEEN


@pytest.mark.parametrize(
    "patch", [*_patches.OPTIONAL, _patches.PAGINATION, _patches.SERVER, *_patches.NEEDED], ids=lambda one: one.module
)
def test_each_says_why(patch: Any) -> None:
    assert patch.replaces and patch.why.endswith(".")
    folder = Path(_patches.__file__).parent
    assert (folder / f"{patch.module.replace('.', os.sep)}.py").exists() or patch.module.startswith("..")
