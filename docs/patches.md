# What is changed in Django

unchained is made of Django, django-ninja and nanodjango, and replaces a few of their functions. All of them are
listed in `unchained/_patches/__init__.py`, and a test fails when one is missing there.

They are applied in the whole process when unchained is imported, in a regular Django project too.

## Only for speed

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
| django-ninja | Answers | Each object is wrapped, copied and written value by value in Python |
| django-ninja | Pages | The rows are counted, even when the page tells how many there are, and objects are made of them |
| django-ninja | Sync `auth=[...]` of async views | Each one goes to a thread by itself, even when the next one does too |
| django-ninja | `django_auth`, also for staff and superusers, in async views | The user is fetched in a thread, with another connection. It uses the [async driver](database.md) instead, unless a login backend or a session of your own may wait for something else |
| uvicorn | The access log | Each line copies its record twice, for words that are the same for most requests |

Each one knows what the library's own code does, and nothing of yours. So it steps aside for a class that has its own
version of a method, and for a function that another package replaced first, such as a tool that measures requests: that
request is then as slow as without unchained, and as right.

`Unchained` also has its own request handler, a class that inherits from Django's, which is left as it is. It goes to a
thread only for what can block.

To know whether a bug comes from one of these, leave them all out:

```bash
UNCHAINED_PATCHES=0 unchained run
```

If it is gone, it is ours: please open an issue. The tests of unchained run in this way too.

### What you may notice

Answers:

- They hold the same data as with django-ninja, in the text of [who writes them](msgspec.md): a duration of an hour is
  `"PT1H"`, there are no spaces after `:` and `,`, and characters are not escaped.
- A serializer with `when_used="json"` runs, as in FastAPI. It does not with django-ninja, nor with
  `UNCHAINED_PATCHES=0`.
- When a request or an answer is wrong, its validators can run twice: django-ninja reads it again to say why.
- A page is counted after its rows are read, and not at all when it is not full.

Streams, which are sent as they are read:

- The headers and the first parts are gone when an error comes later.
- What a stream reads from stays open until the client has all of it: a file, or the connection of a query. Slow
  clients can hold all the connections of a pool, so read the rows first when they are few.

Threads serve several requests, as with WSGI:

- What you leave in a `threading.local` is there for a later request. Use a `ContextVar`.
- `CONN_MAX_AGE` works: see [Database](database.md#connections).
- A thread where a transaction was left open is never used again.
- Passwords are hashed in as many threads as there are processors: more logins wait for their turn, and the memory is
  that of so many hashes at most. A `set_password` of yours runs in the thread of its request.

Requests:

- `request.user` and `await request.auser()` fetch the user once for both.
- `request.resolver_match.tried` only has the routes that could match, without `DEBUG`.
- `request.headers` begins with the cookies, the type and the length of the content.
- A request leaves the memory as soon as it is answered, unless its messages were read, or the client left early.
- A file without a usable name can't add fields to its form, as it could with Django.

Memory and time:

- What is prepared for queries takes up to about 16 MB in each process. The first query of a shape takes about a third
  longer than with Django.
- A schema is prepared at its first answer, in a few milliseconds.

### Middleware that never waits

Django runs a middleware that has sync code in a thread. One that only looks at the request or changes headers can
say that it needs none:

```python
from django.utils.deprecation import MiddlewareMixin  # django.middleware from Django 6.2


class Version(MiddlewareMixin):
    unchained_blocks = False

    def process_response(self, request, response):
        response["X-Version"] = "2"
        return response
```

!!! warning

    A wrong `unchained_blocks = False` stops the whole server while it waits, for all requests. Anything that uses the
    database, the cache, a file or the network blocks, and so does `request.user`, or a session that was not read.
    Django's ORM raises `SynchronousOnlyOperation` there; the rest gives no error.

It can be a method, `def unchained_blocks(self, request) -> bool`, for one that sometimes saves something at the end: it
is asked just before `process_response`. The rest must never wait. It is read on the class itself: a subclass, which
may do more, has to say it again.

It is for a `MiddlewareMixin` that keeps its `__call__`: any other one can be written with `async def`. There is
no thread at all once each middleware says so or is async. When one is not, the sync ones share a single trip. The
default middleware of Django and whitenoise do not say it themselves, so unchained does it for them.

A task that outlives its request can't use `sync_to_async` when a middleware only has sync code or a `__call__` of its
own. It is the same with Django alone.

## Needed

| Library | What | Why |
| --- | --- | --- |
| Django, asgiref | Where the ORM keeps its connections, and how it runs from async code | To use async drivers without threads: see [Database](database.md) |
| Django | How `IN` and the ids are written, for asyncpg only | A query has one text for any values: see [Database](database.md#postgresql-drivers) |
| nanodjango | The globals of its app | To have several apps in one process, for instance in tests |
| nanodjango | Its plugins for packages that are not installed | They do nothing, and take a fifth of the start |

The first one is applied by `Unchained`, or by `"unchained.asyncdb"` in `INSTALLED_APPS`.

## Versions

Most of this depends on private parts of the libraries, so unchained only accepts the versions that its tests pass
with: Django 5.2 to 6.1, and django-ninja 1.8. The tests run with the oldest and the newest of each library. The limits
move once they pass with the next one.
