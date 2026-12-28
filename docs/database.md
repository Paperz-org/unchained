# Database

The database is Django's: models, migrations, `DATABASES`. In async views, its queries wait on the event loop,
without a thread, when the database has an async driver:

| Database | Install | Driver |
| --- | --- | --- |
| PostgreSQL | `unchained[asyncpg]` | asyncpg, the fastest |
| PostgreSQL | `unchained[postgresql]` | psycopg 3 |
| MySQL, MariaDB | `unchained[mysql]` | aiomysql |
| SQLite, Oracle, others | | none: Django's threads, with the same code |

There is nothing to turn on. `DATABASES` stays as in any Django project:

```python
app = Unchained(
    DATABASES={
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": "shop",
            "OPTIONS": {"pool": {"max_size": 20}},
        }
    }
)
```

If one of the databases has no async driver, all of them use threads.

## Async views

Use the async methods of Django (`aget`, `acreate`, `async for`...), or return a queryset as it is, alone, in a dict, in a
`Status`, or from a view with `@paginate`:

```python title="main.py"
from django.db import models
from unchained import Schema, Unchained, atomic

app = Unchained()


class Book(models.Model):
    title = models.CharField(max_length=100, unique=True)


class BookOut(Schema):
    title: str


@app.get("/books")
async def books() -> list[BookOut]:
    return Book.objects.order_by("title")


@app.post("/books")
async def add(title: str) -> BookOut:
    async with atomic():
        book = await Book.objects.acreate(title=title)
        await Book.objects.filter(title="Draft").adelete()
    return book
```

```console
$ curl -X POST "localhost:8000/api/books?title=Dune"
{"title": "Dune"}
$ curl localhost:8000/api/books
[{"title": "Dune"}]
```

`atomic` is Django's, which also works with `async with` and on an `async def`. The tasks started inside, with
`asyncio.gather` for instance, are part of the transaction, and their queries run one after the other. Outside of
it, each query has its own connection, so those of a `gather` run at the same time.

## Lists

Return the query, not a list of it:

```python
class ArticleOut(Schema):
    id: int
    title: str


@app.get("/articles")
async def articles() -> list[ArticleOut]:
    return Article.objects.order_by("-published")[:20]
```

Only the columns that the schema reads are asked for, and the answer is made from the rows, without objects of the
model. A long text that the schema leaves out is never read.

The objects are still made when they matter: a schema with `resolve_` methods, a file, a queryset with `only`,
`annotate` or `distinct`, a queryset or a model that changes how objects are loaded, or a
listener of `pre_init` or `post_init`.

Give an order to a list when its order matters. Without `order_by`, or when several objects are equal in it, the
database is free to choose which comes first, and it may choose differently than for the query that Django alone makes.
For pages, end the order with a unique column, such as `order_by("-published", "pk")`.

### Relations

An answer loads the relations that its schema reads:

```python
class BookOut(Schema):
    title: str
    author: AuthorOut
    tags: list[TagOut]


@app.get("/books")
async def books() -> list[BookOut]:
    return Book.objects.order_by("title")
```

This makes two queries: the books with their author, then all their tags. Django alone would ask for the author and
the tags of each book, which is 41 queries for 20 books, and an error in an async view.

What the view asks for with `select_related` or `prefetch_related` is kept, a `Prefetch` with its own queryset too:
only what is missing is added. No object leaves the list because a relation has nothing: a foreign key whose object is
gone gives `null` if the field allows it. This does not see what a `resolve_` method reads: ask for it in the view.

To choose all of it yourself, turn it off for the app:

```python
app = Unchained(LOAD_RELATIONS=False)
```

## Sync code that uses the ORM

`run_sync` calls sync code from an async view, without a thread:

```python
from unchained import run_sync

total = await run_sync(compute_total, order)
```

Only the queries let the event loop go. What else blocks in that function, such as an HTTP request or a long
calculation, stops all the other requests; it goes in `sync_to_async`, which takes a thread. This is also true of
your `save()` methods and signal receivers, which `asave()` runs on the event loop.

In that code, `async_to_sync(..., force_new_loop=True)` runs in another thread, outside of the current transaction.

## Connections

Each process has a pool for async code. Sync views have Django's connections, one per thread, or
[its own pool](https://docs.djangoproject.com/en/stable/ref/databases/#connection-pool) when `OPTIONS` has a
`pool`: count both in the limit of the server.

| In `OPTIONS["pool"]` | Default | |
| --- | --- | --- |
| `max_size` | 20 | Connections at most. A query waits for one when they are all used |
| `timeout` | 30 | Seconds it waits before an error |
| `max_lifetime` | 3600 | Seconds before a connection is replaced |

`CONN_HEALTH_CHECKS=True` checks a connection each time it is used. Without it, the first query after a restart
of the database fails, and the next ones get a new connection.

`CONN_MAX_AGE` is for sync code: its thread keeps the connection for the next requests, with what `SET` changed. Use
`CONN_HEALTH_CHECKS=True` with it.

## PostgreSQL drivers

With `unchained[asyncpg]`, async code uses asyncpg. Sync code always uses psycopg. Values, errors and the
rest are the same: types that asyncpg does not read as psycopg does go through psycopg.

psycopg is used in async code too when:

- `OPTIONS` has something asyncpg does not have, such as `service` or `keepalives`;
- `DISABLE_SERVER_SIDE_CURSORS=True` or `OPTIONS={"prepare_threshold": None}`, which are for poolers like
  PgBouncer in transaction mode: they may give each query another connection, without the statements that
  asyncpg has prepared.

`OPTIONS={"driver": "psycopg"}` or `"asyncpg"` chooses. With a pooler, `"asyncpg"` keeps nothing prepared, and a
query outside a transaction takes two more trips to the server.

PostgreSQL prepares a query once for each text, and asyncpg keeps the last 100. So that `id__in=[...]` and
`prefetch_related` have one text for any values, their list is sent as one parameter: the server sees `id = ANY($1)`
instead of `id IN ($1, $2, $3)`, which means the same, without a limit on the number of values. `str(queryset.query)`
and `connection.queries` still show `IN`.

When a table changes while the server runs, asyncpg prepares its queries again. One case fails, once for the
whole process: a query that is not the first of its transaction, with `cached statement plan is invalid`.

## Without unchained

`unchained.asyncdb` works in any Django project: add it to `INSTALLED_APPS`, set the `ENGINE` to
`unchained.asyncdb.postgresql` or `unchained.asyncdb.mysql`, and import `atomic` and `run_sync` from it.

It is a part of unchained for now, so importing it also loads what unchained changes in Django: the route is found
in one step, and the SQL of a query already seen is not written again.
