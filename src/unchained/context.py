"""The app, for the code that runs in it. There is one per process."""

from typing import TYPE_CHECKING, Annotated, Any

from ninja.errors import ConfigError
from typing_extensions import TypeVar

from .injection import Depends
from .settings import UnchainedSettings

if TYPE_CHECKING:
    from .app import Unchained


class BaseState:
    """What the requests share, on `app.state`. Subclass it to give it types."""


StateT = TypeVar("StateT", bound=BaseState, default=BaseState)
SettingsT = TypeVar("SettingsT", bound=UnchainedSettings, default=UnchainedSettings)
AppT = TypeVar("AppT", default="Unchained[Any, Any]")

_apps: list["Unchained[Any, Any]"] = []


def _get_app() -> Any:
    if not _apps:
        raise ConfigError("There is no app: create one with Unchained()")
    return _apps[-1]


def _get_state() -> Any:
    return _get_app().state


def _get_settings() -> Any:
    return _get_app().settings


#: `app: AppDependency`
AppDependency = Annotated[AppT, Depends(_get_app)]
#: `state: StateDependency[MyState]`
StateDependency = Annotated[StateT, Depends(_get_state)]
#: `settings: SettingsDependency[MySettings]`
SettingsDependency = Annotated[SettingsT, Depends(_get_settings)]
