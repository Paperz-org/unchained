"""
nanodjango, without its limit of one app per process.

What nanodjango does (0.18): `Django.__init__` sets Django up for its app and refuses a second one. The views go to a
global list, `nanodjango.app.urlpatterns`. `get_contrib_plugins` loads each plugin, even for a package that is not
there.

The problem: tests have many apps, and Django has one set of settings, models and admin per process. The plugin for
ninja loads `black` in each server, which makes the start slower.

Ours: the first app sets Django up, and the next ones share it. Each has its own urls: the global list is replaced while
nanodjango adds to it, and the handler of a second app gives its own to its requests. The plugins of packages that are
not installed are replaced by empty modules.

What it changes: an app after the first can't have other settings, which is an error. `nanodjango convert` does not know
the API of ninja any more. nanodjango has no types: see the stub.
"""

import sys
from contextlib import contextmanager
from importlib.util import find_spec
from threading import RLock
from types import ModuleType

import nanodjango
from django.apps import apps
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from nanodjango import app as internals
from nanodjango import app_meta
from nanodjango.hookspecs import get_contrib_plugins

for _plugin in get_contrib_plugins():
    # each is named after its package, and does nothing without it. That of ninja, whose package has another name,
    # only serves nanodjango's `convert`, and loads `black` in each server
    if find_spec(_plugin.rpartition(".")[2]) is None:
        sys.modules.setdefault(_plugin, ModuleType(_plugin))


def _not_applied():
    """The migrations the database does not have, in a sentence."""
    from django.db import OperationalError, connection
    from django.db.migrations.executor import MigrationExecutor

    try:
        executor = MigrationExecutor(connection)
        plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
    except OperationalError as error:  # the server can start before its database
        return f"The migrations can't be checked: {error}"
    finally:
        connection.close()
    apps_behind = ", ".join(sorted({migration.app_label for migration, _ in plan}))
    return f"Migrations to apply, with `unchained migrations apply`: {len(plan)}, in {apps_behind}" if plan else ""


_lock = RLock()
_missing = object()


class Django(nanodjango.Django):
    _first = None

    def __init__(self, asked, **django):
        type(self)._instantiated = False  # let the next one in
        first = Django._first
        if first is None:
            super().__init__(**django)
            self._asked = asked
            self._urls = internals.urlpatterns
            Django._first = self
            return

        app_meta._app_module = first.app_module
        for name, value in asked.items():
            if first._asked.get(name, _missing) != value and getattr(settings, name, _missing) != value:
                raise ImproperlyConfigured(f"{name}: Django's settings are shared, give them to the first app")
        for name in ("app_name", "app_module", "app_path", "pm", "_settings", "_templates", "_templatetag"):
            setattr(self, name, getattr(first, name))
        self._routes = {}
        self._prepared = False
        self._urls = []

    def _config(self, _settings):
        """nanodjango's, with an error that says what to do about a user model."""
        try:
            super()._config(_settings)
        except ImproperlyConfigured as error:
            if "AUTH_USER_MODEL refers to" not in str(error):
                raise
            raise ImproperlyConfigured(
                f"{settings.AUTH_USER_MODEL}: Django needs the user model before this file declares its own. "
                "Put it in an app, listed in EXTRA_APPS"
            ) from error

    @contextmanager
    def _own_urls(self):
        """nanodjango adds the urls to a global: ours, in here."""
        with _lock:
            before, internals.urlpatterns = internals.urlpatterns, self._urls
            try:
                yield
            finally:
                internals.urlpatterns = before

    def route(self, pattern, include=None, **options):  # pyright: ignore[reportIncompatibleMethodOverride]
        """nanodjango's, which adds to its global list twice: for an `include`, and once it has the view."""
        with self._own_urls():
            register = super().route(pattern, include, **options)

        def decorate(view):
            with self._own_urls():
                return register(view)

        return decorate

    def _prepare(self, is_prod=False):
        """nanodjango's, which adds the urls of the app, then leaves the app config without its module of models."""
        with self._own_urls():
            # removed by the first app that is prepared, when there are no models
            settings.MIGRATION_MODULES.setdefault(self.app_name, f"{self.app_name}.migrations")
            super()._prepare(is_prod)
        config = apps.get_app_config(self.app_name)
        if config.models:
            # without it, Django gives no permissions to the models
            config.models_module = sys.modules[self.app_name]

    def mark_async(self):
        # not on the class, which the other apps share
        self._has_async_view = True

    @property
    def has_async(self):
        # one server for all: the views never change it
        return True

    def serve(self, host=None):  # pyright: ignore[reportIncompatibleMethodOverride]  # ty: ignore[incompatible-method-override]
        """Only a server: the database is the deployment's, which `migrations apply` brings up to date once for all."""
        import uvicorn

        host, port = self._ready(host)
        uvicorn.run(
            f"{self.app_name}:{self.instance_name}",
            host=host,
            port=port,
            interface="asgi3",
            # uvicorn's 5 seconds count the start of a process too: a slow machine killed each one before its end
            timeout_worker_healthcheck=30,
        )

    def _ready(self, host):
        """What precedes any production server. The address it is asked to have."""
        self._prepare(is_prod=True)
        if missing := _not_applied():
            print(missing, file=sys.stderr)
        address, _, port = (sys.argv[1] if host is None and len(sys.argv) > 1 else host or "").partition(":")
        return address or "0.0.0.0", int(port or 8000)

    def _handler(self, handler):
        """Django's handler, answering with the urls of this app."""
        if self is not Django._first:
            urls = ModuleType("urls")
            vars(urls)["urlpatterns"] = self._urls
            kind = handler.request_class

            def request(*args):
                made = kind(*args)
                made.urlconf = urls
                return made

            handler.request_class = request
        return handler
