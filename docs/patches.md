# What is changed in Django

unchained is made of Django, django-ninja and nanodjango, and replaces a few of their functions. All of them are
listed in `unchained/_patches/__init__.py`, and a test fails when one is missing there.

They are applied in the whole process when unchained is imported, in a regular Django project too.

## Only for speed

The answers are the same with and without these:

| Library | What | Why |
| --- | --- | --- |
| Django | Headers of requests and answers, charsets, hosts | The same few are worked out again for each request |
| Django | Settings | Each one that is read is first looked for among the methods of the settings |
| Django | Routes | They are tried one by one: the last of 400 costs more than a query |
| Django | Forms with files | They are read in small pieces, even when they are whole in memory |
| Django | Filters, `get`, `first`, and the text of queries | What they mean is worked out again each time, while only the values change. It is prepared once for each shape of query |
| Django | The values of an `INSERT` | Each one goes through several methods, most of which give it back as it is. They are prepared a column at a time |
| Django | `prefetch_related` | It makes a manager and a query for each object, only to keep a list in them |
| Django | Objects made from a row, or with `Model(...)` | They go through all that `Model(...)` accepts, even with only the values of their columns |
| Django | Sync streams and files | They are read to their end before any of it is sent, and are whole in memory |
| Django | Passwords in async code | They are hashed on the event loop, where every other request waits: login, unknown users, `acreate_user` |
| asgiref | A name that a `Local` does not have | Most that are looked for are missing, and each writes an error that no one reads |
| django-ninja | What a request sends | It goes through Python code that is there for the objects of Django, and where each parameter goes is worked out again |
| django-ninja | Answers | Objects are made, wrapped, then read one by one, when their columns are all that is needed. JSON is written by Python's `json`; pydantic does it here, with its own formats for dates and durations |
| django-ninja | Answers and streams made of dictionaries or schemas | Each one is wrapped as an object of Django would be, before it is checked |
| django-ninja | Pages | The rows are counted, even when the page tells how many there are, and objects are made of them |
| django-ninja | Sync `auth=[...]` of async views | Each one goes to a thread by itself, even when the next one does too |
| django-ninja | `django_auth`, also for staff and superusers, in async views | The user is fetched in a thread, with another connection. It uses the [async driver](database.md) instead, unless a login backend or a session of your own may wait for something else |
| uvicorn | The access log | Each line copies its record twice, for words that are the same for most requests |

Two of them also change when things happen. A sync stream is sent as it is read, so its headers and first parts are
gone when an error comes later: Django would have sent nothing but the headers. And passwords are hashed in a thread.

`Unchained` also has its own request handler, a class that inherits from Django's. It goes to a thread only for
what can block, and keeps its threads for the next requests. Its requests do not hold themselves, so they leave the
memory as soon as they are answered, and `request.user` and `await request.auser()` fetch the user once for both.
Django's own handler is left as it is.

To know whether a bug comes from one of these, leave them all out:

```bash
UNCHAINED_PATCHES=0 unchained run
```

If it is gone, it is ours: please open an issue. The tests of unchained run in this way too.

### Middleware that never waits

Django runs a middleware that has sync code in a thread. One that only looks at the request or changes headers can
say that it needs none:

```python
from django.utils.deprecation import MiddlewareMixin  # django.middleware from Django 6.2


class Version(MiddlewareMixin):
    blocks = False

    def process_response(self, request, response):
        response["X-Version"] = "2"
        return response
```

!!! warning

    A wrong `blocks = False` stops the whole server while it waits, for all requests. Anything that uses the
    database, the cache, a file or the network blocks, and so does `request.user`, or a session that was not read.
    Django's ORM raises `SynchronousOnlyOperation` there; the rest gives no error.

`blocks` can be a method, `def blocks(self, request) -> bool`, for one that sometimes saves something at the end: it
is asked just before `process_response`. The rest must never wait.

It is for a `MiddlewareMixin` that keeps its `__call__`: any other one can be written with `async def`. There is
no thread at all once each middleware says so or is async. When one is not, the sync ones share a single trip. The
default middleware of Django and whitenoise do not say it themselves, so unchained does it for them.

## Needed

| Library | What | Why |
| --- | --- | --- |
| Django, asgiref | Where the ORM keeps its connections, and how it runs from async code | To use async drivers without threads: see [Database](database.md) |
| Django | How `IN` and the ids are written, for asyncpg only | A query has one text for any values: see [Database](database.md#postgresql-drivers) |
| nanodjango | The globals of its app | To have several apps in one process, for instance in tests |
| nanodjango | Its plugins for packages that are not installed | They do nothing, and take a fifth of the start |

The first one is applied by `Unchained`, or by `"unchained.asyncdb"` in `INSTALLED_APPS`.

## Versions

Most of this depends on private parts of the libraries. That is why the versions that unchained accepts have a
limit, which moves once the tests pass with the next one: Django 5.2 to 6.1 for now.
