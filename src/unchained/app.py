"""A whole Django site in one file."""

import inspect
import sys
from functools import partial, wraps
from typing import Any, Generic

from django.core.exceptions import ImproperlyConfigured
from django.core.handlers.asgi import ASGIHandler
from django.http import HttpRequest

from . import _patches, context
from ._patches.nanodjango import Django
from ._settings import read_again
from .admin import UnchainedAdmin
from .asyncdb.scopes import install
from .context import BaseState, SettingsT, StateT
from .injection import Call, automatic
from .lifespan import Lifespan, LifespanFunction, Message, Receive, Send
from .routing import API
from .settings import in_capitals, load


class Unchained(API, Django, Generic[StateT, SettingsT]):
    """
    An API and the Django site around it.

        app = Unchained(title="Shop", state=MyState(), settings=MySettings(), EXTRA_APPS=["shop"])

    Options in lower case are those of the API, in capitals those of Django. Besides
    the API, there are pages with `@app.route`, the admin with `@app.admin`, `app.render`, templates...

    A process can have several apps, for instance one per test. They share Django's settings,
    models and admin, which come from the first one.
    """

    #: the documentation page is given the app, and Django's templates call what they can
    do_not_call_in_templates = True

    admin: UnchainedAdmin
    _application: Any = None
    _lifespan: LifespanFunction | None = None
    settings: SettingsT
    state: StateT

    def __init__(
        self,
        *,
        admin: UnchainedAdmin | None = None,
        state: StateT | None = None,
        settings: SettingsT | None = None,
        lifespan: LifespanFunction | None = None,
        **options: Any,
    ) -> None:
        api = {name: options.pop(name) for name in [*options] if not name.isupper()}
        shared: Any = state or BaseState()
        loaded, django = load(settings, options)
        own: Any = loaded
        Django.__init__(self, {**in_capitals(loaded), **options}, **django)
        read_again()
        API.__init__(self, **api)

        self.admin = admin or UnchainedAdmin()
        self.settings = own
        self.state = shared
        self.add_decorator(self._mark, mode="view")
        context._apps.append(self)
        if lifespan:
            self.lifespan(lifespan)
        # uvicorn looks here to tell ASGI from WSGI, then calls the class
        vars(self)["__call__"] = self.asgi

    @property
    def _api(self) -> "Unchained[StateT, SettingsT]":
        """What nanodjango puts under /api/."""
        return self

    def _mark(self, view: Call) -> Call:
        """Let the injection know which app is answering."""

        @wraps(view)
        def marked(request: HttpRequest, *args: Any, **values: Any) -> Any:
            vars(request)["_unchained_app"] = self
            return view(request, *args, **values)

        return marked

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
        install()

    def _pre_xsgi(self, is_prod: bool = True) -> None:
        self._check_secret(is_prod)
        super()._pre_xsgi(is_prod)
        if "uvicorn.logging" in sys.modules:
            _patches.apply(_patches.SERVER)

    def _check_secret(self, is_prod: bool) -> None:
        if is_prod and self.settings.django.SECRET_KEY == "not-a-secret":  # nanodjango's default
            raise ImproperlyConfigured("Set DJANGO_SECRET_KEY, or Unchained(SECRET_KEY=...), to run in production")

    # nanodjango sets Django up again for every request; once is enough

    async def asgi(self, scope: Message, receive: Receive, send: Send, is_prod: bool = True) -> None:
        if self._application is None:
            self._pre_xsgi(is_prod)
            handler: ASGIHandler
            if _patches.ARE_ON:
                from ._patches.django.handler import Handler  # needs Django to be set up

                handler = Handler()
            else:
                handler = ASGIHandler()
            self._application = Lifespan(self._handler(handler), self._lifespan)
        await self._application(scope, receive, send)

    def wsgi(self, environ: dict[str, Any], start_response: Any, is_prod: bool = True) -> Any:
        if self._application is None:
            from django.core.wsgi import get_wsgi_application

            self._pre_xsgi(is_prod)
            self._application = self._handler(get_wsgi_application())
        return self._application(environ, start_response)

    def __call__(self, *args: Any) -> Any:
        """WSGI is called with two arguments, ASGI with three."""
        return self.wsgi(*args) if len(args) == 2 else self.asgi(*args)


automatic[Unchained] = context.get_app
