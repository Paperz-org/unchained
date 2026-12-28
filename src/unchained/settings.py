"""
Settings, from the environment, `.env`, a module or the code.

`UnchainedSettings` holds the settings of the app: subclass it, its fields are read from
`UNCHAINED_*` variables and `.env`. Fields in capitals are also given to Django.
"""

import importlib
import os
import sys
from collections.abc import Callable
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Any

from django.conf import global_settings
from pydantic_settings import BaseSettings, SettingsConfigDict


class UnchainedSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="allow",
        case_sensitive=False,
        env_prefix="UNCHAINED_",
        env_nested_delimiter="__",
    )

    @property
    def django(self) -> Any:
        """Django's settings, as they are in the end."""
        from django.conf import settings

        return settings

    def __getattr__(self, name: str) -> Any:
        # nanodjango looks for Django's settings on `app.settings`
        own: Any = getattr(BaseSettings, "__getattr__")  # noqa: B009 - pydantic hides it from type checkers
        try:
            return own(self, name)
        except AttributeError:
            if not name.isupper():
                raise
        return getattr(self.django, name)


class MergeStrategy(StrEnum):
    #: add to the lists and dicts of the defaults
    MERGE = "merge"
    #: replace them
    OVERRIDE = "override"


class MandatoryDjangoSettings:
    """Django settings as a class: its attributes in capitals."""

    merge_strategy = MergeStrategy.MERGE

    @classmethod
    def get_settings(cls) -> dict[str, Any]:
        found = {name: getattr(cls, name) for name in dir(cls) if name.isupper()}
        if cls.merge_strategy == MergeStrategy.MERGE:
            return {name: _merging(name, value) for name, value in found.items()}
        return found


class DefaultDjangoSettings(MandatoryDjangoSettings):
    """Added to the default settings."""


class BaseDjangoSettings(MandatoryDjangoSettings):
    """In the place of the default settings."""

    merge_strategy = MergeStrategy.OVERRIDE


def _merge(value: Any, default: Any) -> Any:
    if isinstance(value, dict) and isinstance(default, dict):
        return {**default, **value}
    if isinstance(value, (list, tuple)) and isinstance(default, (list, tuple)):
        return [*default, *(item for item in value if item not in default)]
    return value


def _merging(name: str, value: Any) -> Any:
    """What nanodjango calls with the default, when there is one."""
    return partial(_merge, value) if hasattr(global_settings, name) else value


def _from_module(path: str) -> tuple[UnchainedSettings, dict[str, Any]]:
    """
    The settings of `UNCHAINED_SETTINGS_MODULE`: an `UnchainedSettings` class, a Django settings
    class, and constants. `DJANGO_DEBUG` is Django's `DEBUG`; the others are the app's.
    """
    if "" not in sys.path:
        sys.path.insert(0, "")
    module = importlib.import_module(path)
    classes = [value for value in vars(module).values() if isinstance(value, type) and value.__module__ == path]
    settings = next((kind for kind in classes if issubclass(kind, UnchainedSettings)), UnchainedSettings)()

    django: dict[str, Any] = {}
    for kind in classes:
        if issubclass(kind, MandatoryDjangoSettings):
            django |= kind.get_settings()
    for name, value in vars(module).items():
        if name.isupper() and name.startswith("DJANGO_"):
            django[name.removeprefix("DJANGO_")] = value
        elif name.isupper():
            setattr(settings, name, value)
    return settings, django


def in_capitals(settings: UnchainedSettings) -> dict[str, Any]:
    """The fields meant for Django."""
    return {name: getattr(settings, name) for name in type(settings).model_fields if name.isupper()}


def load(settings: UnchainedSettings | None, given: dict[str, Any]) -> tuple[UnchainedSettings, dict[str, Any]]:
    """The settings of the app, and those for Django: `given` in the code wins over the rest."""
    django: dict[str, Any] = {}
    if settings is None:
        settings = UnchainedSettings()
        module = os.environ.get("UNCHAINED_SETTINGS_MODULE") or getattr(settings, "settings_module", None)
        if module:
            settings, django = _from_module(module)
    django = {**DEFAULTS, **django, **in_capitals(settings), **given}
    django["INSTALLED_APPS"] = partial(_with_theme, django.get("INSTALLED_APPS"))
    if "DATABASES" in django:
        django["DATABASES"] = partial(_with_async_engines, django["DATABASES"])
    django["TEMPLATES"] = partial(_with_cache, django.get("TEMPLATES"))
    return settings, django


JAZZMIN = {
    "site_title": "Unchained",
    "site_header": "Unchained",
    "site_brand": "Unchained App",
    "show_ui_builder": True,
}

DEFAULTS: dict[str, Any] = {
    "ADMIN_URL": "admin/",
    "JAZZMIN_SETTINGS": JAZZMIN,
    "JAZZMIN_UI_TWEAKS": {"default_theme_mode": "auto"},
    # Django warns about a folder that isn't there
    "STATICFILES_DIRS": lambda folders: [folder for folder in folders if Path(folder).is_dir()],
}


def _with_theme(given: list[str] | Callable[[list[str]], list[str]] | None, default: list[str]) -> list[str]:
    """The theme goes before the admin, whose templates it replaces."""
    apps = ["jazzmin", *default]
    if given is None:
        return apps
    changed: Any = given(apps) if callable(given) else given
    return list(changed)


def _with_cache(given: Any, default: Any) -> Any:
    """nanodjango's templates, each compiled once."""
    for engine in default:
        options = engine["OPTIONS"]
        options["loaders"] = [("unchained._templates.Loader", options["loaders"])]
    return default if given is None else given(default) if callable(given) else given


ASYNC_ENGINES = {f"django.db.backends.{name}": f"unchained.asyncdb.{name}" for name in ("postgresql", "mysql")}


def _with_async_engines(given: Any, default: Any) -> Any:
    """The engines of Django that can wait for the database without a thread."""
    databases: Any = given(default) if callable(given) else given
    return {
        alias: {**options, "ENGINE": ASYNC_ENGINES.get(options["ENGINE"], options["ENGINE"])} if options else options
        for alias, options in databases.items()
    }
