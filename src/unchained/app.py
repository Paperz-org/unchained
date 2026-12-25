"""A whole Django site in one file."""

import inspect
from collections.abc import Callable
from functools import partial
from typing import Any, Generic

from django.core.exceptions import ImproperlyConfigured

from . import context
from ._nanodjango import Django
from ._settings import read_again
from .admin import UnchainedAdmin
from .context import BaseState, SettingsT, StateT
from .injection import View, automatic
from .lifespan import Lifespan, LifespanFunction, Message, Receive, Send
from .routing import API, Routes
from .settings import load


class Unchained(Routes, Django, Generic[StateT, SettingsT]):
    """
    A Django site with FastAPI's interface.

        app = Unchained(title="Shop", state=MyState(), settings=MySettings(), EXTRA_APPS=["shop"])

    Options in lower case are those of the API, in capitals those of Django. Besides
    the API, there are pages with `@app.route`, the admin with `@app.admin`, `app.render`, templates...
    """

    admin: UnchainedAdmin
    _api: API
    _application: Any = None
    _lifespan: LifespanFunction | None = None
    settings: SettingsT
    state: StateT

    def __init__(
        self,
        *,
        api: API | None = None,
        admin: UnchainedAdmin | None = None,
        state: StateT | None = None,
        settings: SettingsT | None = None,
        lifespan: LifespanFunction | None = None,
        **options: Any,
    ) -> None:
        api_options = {name: options.pop(name) for name in [*options] if not name.isupper()}
        if api and api_options:
            raise TypeError(f"Give {', '.join(api_options)} to your API")

        shared: Any = state or BaseState()
        loaded, django = load(settings, options)
        own: Any = loaded
        super().__init__(**django)
        read_again()

        self._api = api or API(**api_options)
        self.admin = admin or UnchainedAdmin()
        self.settings = own
        self.state = shared
        context._apps.append(self)
        if lifespan:
            self.lifespan(lifespan)

    @property
    def api(self) -> API:
        return self._api

    @property
    def _target(self) -> API:
        return self.api

    def exception_handler(self, error: type[Exception]) -> Callable[[View], View]:
        """Answer `error` with the response of the decorated `handler(request, error)`."""
        return self.api.exception_handler(error)

    def lifespan(self, function: LifespanFunction) -> LifespanFunction:
        """Run the decorated generator around the life of the server. It can ask for the app."""
        if self._lifespan:
            raise ValueError("There is already a lifespan")
        self._lifespan = partial(function, self) if inspect.signature(function).parameters else function
        self.mark_async()
        return function

    def _prepare(self, is_prod: bool = False) -> None:
        self._check_secret(is_prod)
        super()._prepare(is_prod)

    def _pre_xsgi(self, is_prod: bool = True) -> None:
        self._check_secret(is_prod)
        super()._pre_xsgi(is_prod)

    def _check_secret(self, is_prod: bool) -> None:
        if is_prod and self.settings.django.SECRET_KEY == "not-a-secret":  # nanodjango's default
            raise ImproperlyConfigured("Set DJANGO_SECRET_KEY, or Unchained(SECRET_KEY=...), to run in production")

    # nanodjango sets Django up again for every request; once is enough

    async def asgi(self, scope: Message, receive: Receive, send: Send, is_prod: bool = True) -> None:
        if self._application is None:
            from django.core.asgi import get_asgi_application

            self._pre_xsgi(is_prod)
            django: Any = get_asgi_application()
            self._application = Lifespan(django, self._lifespan)
        await self._application(scope, receive, send)

    def wsgi(self, environ: dict[str, Any], start_response: Any, is_prod: bool = True) -> Any:
        if self._application is None:
            from django.core.wsgi import get_wsgi_application

            self._pre_xsgi(is_prod)
            self._application = get_wsgi_application()
        return self._application(environ, start_response)

    __call__ = wsgi


automatic[Unchained] = context.get_app
