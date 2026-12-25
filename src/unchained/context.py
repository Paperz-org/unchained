"""The app, for the code that runs in it. There is one per process."""

from typing import TYPE_CHECKING, Any

from ninja.errors import ConfigError
from typing_extensions import TypeVar

from .injection import automatic
from .settings import UnchainedSettings

if TYPE_CHECKING:
    from .app import Unchained


class BaseState:
    """What the requests share, on `app.state`. Subclass it to give it types."""


StateT = TypeVar("StateT", bound=BaseState, default=BaseState)
SettingsT = TypeVar("SettingsT", bound=UnchainedSettings, default=UnchainedSettings)

_apps: list["Unchained[Any, Any]"] = []


def get_app() -> Any:
    if not _apps:
        raise ConfigError("There is no app: create one with Unchained()")
    return _apps[-1]


# `def view(state: MyState, settings: MySettings)`; the app itself is added in app.py
automatic[BaseState] = lambda: get_app().state
automatic[UnchainedSettings] = lambda: get_app().settings
