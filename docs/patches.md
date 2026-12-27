# What is changed in Django

unchained is made of Django, django-ninja and nanodjango, and replaces a few of their functions. All of them are
listed in `unchained/_patches/__init__.py`, and a test fails when one is missing there.

They are applied in the whole process when unchained is imported, in a regular Django project too.

## Only for speed

The answers are the same with and without these:

| Library | What | Why |
| --- | --- | --- |
| Django | Headers, charsets, hosts | The same few are worked out again for each request |
| Django | Settings | Each one that is read is first looked for among the methods of the settings |
| Django | Routes | They are tried one by one: the last of 400 costs more than a query |
| Django | Forms with files | They are read in small pieces, even when they are whole in memory |
| Django | The text of queries, and what a filter means | Both are worked out again each time, while only the values change |
| Django | `prefetch_related` | It makes a manager and a query for each object, only to keep a list in them |
| Django | Objects made from a row | They go through all that `Model(...)` accepts |
| Django | Sync streams and files | They are read to their end before any of it is sent, and are whole in memory |
| Django | Passwords in async code | They are hashed on the event loop, where every other request waits: login, unknown users, `acreate_user` |
| asgiref | Threads | One is started, then ended, for each request with sync code |
| django-ninja | What a request sends | It goes through Python code that is there for the objects of Django |
| django-ninja | Answers | Objects are made, wrapped, then read one by one, when their columns are all that is needed |
| django-ninja | Pages | The rows are counted, even when the page tells how many there are |

Two of them also change when things happen. A sync stream is sent as it is read, so its headers and first parts are
gone when an error comes later: Django would have sent nothing but the headers. And passwords are hashed in a thread.

`Unchained` also has its own request handler, a class that inherits from Django's. It goes to a thread only for
what can block. Django's own handler is left as it is.

To know whether a bug comes from one of these, leave them all out:

```bash
UNCHAINED_PATCHES=0 unchained run
```

If it is gone, it is ours: please open an issue. The tests of unchained run in this way too.

## Needed

| Library | What | Why |
| --- | --- | --- |
| Django, asgiref | Where the ORM keeps its connections, and how it runs from async code | To use async drivers without threads: see [Database](database.md) |
| nanodjango | The globals of its app | To have several apps in one process, for instance in tests |

The first one is applied by `Unchained`, or by `"unchained.asyncdb"` in `INSTALLED_APPS`.

## Versions

Most of this depends on private parts of the libraries. That is why the versions that unchained accepts have a
limit, which moves once the tests pass with the next one: Django 5.2 to 6.1 for now.
