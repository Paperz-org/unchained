import os
from pathlib import Path

import pytest

# every test module builds its own API
os.environ["NINJA_SKIP_REGISTRY"] = "yes"

ONE_APP_PER_TEST = {"functional", "integration", "unit"}


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """These have no Django project: test_apps.py runs them, without pytest-django."""
    return True if collection_path.name in ONE_APP_PER_TEST and config.pluginmanager.hasplugin("django") else None
