import os
from pathlib import Path

import pytest

# every test module builds its own API
os.environ["NINJA_SKIP_REGISTRY"] = "yes"

RUN_APART = {"functional", "integration", "unit", "asyncdb"}


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """These set Django up themselves: test_apps.py and test_asyncdb.py run them, without pytest-django."""
    return True if collection_path.name in RUN_APART and config.pluginmanager.hasplugin("django") else None
