import os
from pathlib import Path

import pytest

# every test module builds its own API
os.environ["NINJA_SKIP_REGISTRY"] = "yes"

#: As in `unchained._patches`, which is not imported before Django has its settings
ARE_ON = os.environ.get("UNCHAINED_PATCHES", "1") != "0"
RUN_APART = {"functional", "integration", "unit", "asyncdb"}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if item.get_closest_marker("patches") and not ARE_ON:
            item.add_marker(pytest.mark.skip(reason="it is about what is faster, which is off"))


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """These set Django up themselves: test_apps.py and test_asyncdb.py run them, without pytest-django."""
    if collection_path.name == "patches" and not ARE_ON:
        return True
    return True if collection_path.name in RUN_APART and config.pluginmanager.hasplugin("django") else None
