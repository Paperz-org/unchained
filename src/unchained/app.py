"""A whole Django site in one file."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from django.core.exceptions import ImproperlyConfigured

from ._nanodjango import Django, UsageError
from ._settings import read_again
from .injection import View
from .lifespan import Lifespan, LifespanFunction, Message, Receive, Send
from .routing import API, Routes


class Unchained(Routes, Django):
    """
    nanodjango's app, with FastAPI's interface.

        app = Unchained(api=API(title="Shop"), EXTRA_APPS=["shop"], ADMIN_URL="admin/")

    Django settings are given in capitals. Everything nanodjango does is there: pages with
    `@app.route`, the admin with `@app.admin`, `app.render`, templates...
    """

    _api: API | None
    _application: Any = None
    _lifespan: LifespanFunction | None = None

    def __init__(self, *, api: API | None = None, **settings: Any) -> None:
        self._api = api
        super().__init__(**settings)
        read_again()

    @property
    def api(self) -> API:
        if self._api is None:
            self._api = API()
        return self._api

    @property
    def _target(self) -> API:
        return self.api

    def exception_handler(self, error: type[Exception]) -> Callable[[View], View]:
        """Answer `error` with the response of the decorated `handler(request, error)`."""
        return self.api.exception_handler(error)

    def lifespan(self, function: LifespanFunction) -> LifespanFunction:
        """Run the decorated generator around the life of the server. See `State`."""
        self._lifespan = function
        self.mark_async()
        return function

    def convert(self, path: Path, name: str, template: str | None = None) -> None:
        """Turn the file into a regular Django project."""
        from .convert import Converter

        if path.exists():
            raise UsageError(f"{path} already exists")
        path.mkdir(parents=True)
        Converter(app=self, path=path, name=name, template=template).build()

    def _prepare(self, is_prod: bool = False) -> None:
        self._check_secret(is_prod)
        super()._prepare(is_prod)

    def _pre_xsgi(self, is_prod: bool = True) -> None:
        self._check_secret(is_prod)
        super()._pre_xsgi(is_prod)

    def _check_secret(self, is_prod: bool) -> None:
        if is_prod and self.settings.SECRET_KEY == "not-a-secret":  # nanodjango's default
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
