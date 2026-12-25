"""Test an API without a server: `TestClient(app.api)`."""

from collections.abc import Generator
from contextlib import contextmanager

from ninja.testing import TestAsyncClient, TestClient

from .injection import Call, overrides

__all__ = ["TestAsyncClient", "TestClient", "override"]


@contextmanager
def override(dependency: Call, replacement: Call) -> Generator[None]:
    """Use `replacement` wherever a view asks for `Depends(dependency)`."""
    before = overrides.copy()
    overrides[dependency] = replacement
    try:
        yield
    finally:
        overrides.clear()
        overrides.update(before)
