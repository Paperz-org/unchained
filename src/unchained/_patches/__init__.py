"""
What unchained changes in the libraries it is made of: all of it is listed here, by library.

Two kinds:

- `OPTIONAL` ones only make requests faster: the answers stay the same. They are applied when unchained is
  imported. `UNCHAINED_PATCHES=0` leaves them out, for instance to know whether a bug comes from one of them.
- `NEEDED` ones are for what unchained does and the library does not. They are applied by what needs them.

`tests/test_patches.py` compares the libraries with and without unchained: one that is not listed fails there.
"""

import os
from importlib import import_module
from typing import NamedTuple


class Patch(NamedTuple):
    #: where it is: a module in this package with an `apply` function, for the optional ones
    module: str
    #: what is replaced
    replaces: tuple[str, ...]
    why: str
    #: what only the last versions of Django have
    recent: tuple[str, ...] = ()
    #: what those before Django 6.1 need
    older: tuple[str, ...] = ()


OPTIONAL = (
    Patch(
        "django.http",
        (
            "django.http.response.ResponseHeaders.__setitem__",
            "django.http.response.ResponseHeaders.__contains__",
            "django.http.response.ResponseHeaders.get",
            "django.core.handlers.asgi.ASGIHandler.send_response",
            "django.core.handlers.asgi.ASGIRequest.__init__",
            "django.http.response._charset_from_content_type_re",
            "django.http.request.split_domain_port",
            "django.http.request.QueryDict.appendlist",
        ),
        "The same headers, charsets and hosts are worked out again for each request.",
    ),
    Patch(
        "django.settings",
        ("django.conf.LazySettings.__getattribute__",),
        "Each setting that is read is first looked for among the methods of the settings.",
    ),
    Patch(
        "django.urls",
        ("django.urls.resolvers.URLResolver.resolve",),
        "Routes are tried one by one: the last of 400 costs more than a query.",
    ),
    Patch(
        "django.uploads",
        (
            "django.http.multipartparser.Parser.__iter__",
            "django.http.multipartparser.parse_header_parameters",
            "django.http.request.parse_header_parameters",
        ),
        "A form is read as a stream, in small pieces, even when it is whole in memory.",
    ),
    Patch(
        "django.queries",
        (
            "django.db.models.sql.compiler.SQLCompiler.as_sql",
            "django.db.models.sql.compiler.SQLInsertCompiler.as_sql",
            "django.db.models.sql.query.Query.add_q",
            "django.db.models.query.QuerySet.get",
            "django.db.models.query.QuerySet.first",
            "django.db.models.options.Options._expire_cache",  # a shape is forgotten when a model changes
            "django.db.models.query_utils.RegisterLookupMixin._clear_cached_class_lookups",
        ),
        "What a query means and its text are worked out again each time, while only its values change.",
    ),
    Patch(
        "django.prefetch",
        ("django.db.models.query.prefetch_one_level",),
        "`prefetch_related` makes a manager and a query for each object, only to keep a list in them.",
    ),
    Patch(
        "django.models",
        (
            "django.db.models.base.Model.from_db",
            "django.db.models.base.Model.__init__",
            "django.db.models.base.ModelBase.__setattr__",  # what is known of a model is forgotten when it changes
            "django.db.models.base.ModelBase.__delattr__",
            "django.db.models.options.Options._expire_cache",
        ),
        "An object goes through all that `Model(...)` accepts, even with only the values of its columns.",
        recent=("django.db.models.base.ModelState.__del__",),
    ),
    Patch(
        "django.streaming",
        ("django.http.response.StreamingHttpResponse.__aiter__",),
        "A sync stream, or a file, is read to its end before any of it is sent.",
    ),
    Patch(
        "django.passwords",
        ("django.contrib.auth.apps.AuthConfig.ready",),  # which replaces what needs the models
        "Hashing a password takes a large part of a second, during which no other request of the server goes on.",
        older=("django.contrib.auth.hashers.acheck_password",),
    ),
    Patch(
        "asgiref",
        ("asgiref.local._CVar.__getattr__",),
        "A name that a `Local` does not have, as most are, costs the text of an error that no one reads.",
    ),
    Patch(
        "ninja.schemas",
        ("ninja.schema.DjangoGetter.__new__",),
        "Each object is wrapped before pydantic reads it, even when pydantic can read it by itself.",
    ),
    Patch(
        "ninja.input",
        ("ninja.params.models.ParamModel.resolve", "ninja.params.models.HeaderModel.get_request_data"),
        "What a request sends goes through Python code that is there for the objects of Django.",
    ),
    Patch(
        "ninja.output",
        ("ninja.operation.Operation._result_to_response", "ninja.operation.Operation._validate_stream_item"),
        "Objects are made, wrapped, then read one by one, when their columns are all that is needed. JSON is written"
        " value by value in Python as soon as there is a date.",
    ),
    Patch(
        "ninja.auth",
        ("ninja.operation.AsyncOperation._run_authentication",),
        "Each sync check of who asks goes to the thread by itself, even when the next one does too. The user of a"
        " session is fetched there, with a connection of its own, while the ORM has an async driver.",
    ),
)

#: Applied by the first `paginate`: ninja reads the page sizes in the settings when its module is imported.
PAGINATION = Patch(
    "ninja.pagination",
    tuple(
        f"ninja.pagination.{kind}.{name}"
        for kind in ("LimitOffsetPagination", "PageNumberPagination")
        for name in ("paginate_queryset", "apaginate_queryset")
    ),
    "The rows are counted for each page, even when the page tells how many there are.",
)

#: Applied before the first request: nothing else needs uvicorn.
SERVER = Patch(
    "uvicorn",
    ("uvicorn.logging.AccessFormatter.formatMessage",),
    "The record of each line in the access log is copied twice, for words that are the same for most requests.",
)

NEEDED = (
    Patch(
        "nanodjango",
        ("nanodjango.app_meta._app_module", "nanodjango.app.urlpatterns", "nanodjango.contrib.django_ninja"),
        "nanodjango allows one app per process, and tests have many. Its plugin for ninja loads `black` in each server.",
    ),
    Patch(
        "..asyncdb.scopes",
        (
            "django.db.connections._connections",
            "django.db.models.base.sync_to_async",
            "django.db.models.query.sync_to_async",
            "django.db.models.fields.related_descriptors.sync_to_async",
            "django.contrib.sessions.backends.db.sync_to_async",
            "django.contrib.contenttypes.fields.sync_to_async",
            "django.utils.asyncio.get_running_loop",
            "asgiref.sync.AsyncToSync.__call__",
        ),
        "The ORM of Django goes to a thread for each query of async code, and has one connection per thread.",
    ),
    Patch(
        "..asyncdb.postgresql.base",
        ("django.db.models.lookups.In.process_rhs", "django.db.models.fields.AutoFieldMixin.get_db_prep_value"),
        "With asyncpg, PostgreSQL would prepare a query again for each number of values, and each size of a key.",
    ),
)

#: Whether the optional ones are wanted
ARE_ON = os.environ.get("UNCHAINED_PATCHES", "1") != "0"

_applied = set[str]()


def apply(*patches: Patch) -> None:
    """Once for each, unless they are off."""
    for patch in patches:
        if ARE_ON and patch.module not in _applied:
            _applied.add(patch.module)
            import_module(f"{__name__}.{patch.module}").apply()
