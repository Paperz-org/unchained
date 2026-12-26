# Contributing

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy && uv run pyright && uv run ty check src examples
```

Where things are:

| File | Role |
| --- | --- |
| `injection.py` | Shows ninja one signature for a view and its dependencies, then resolves them |
| `routing.py` | `API` and `Router`: ninja's, with injection |
| `crud.py` | The endpoints of a model: ninja's schemas, Django's model forms |
| `app.py` | `Unchained`: Django in one file, with the API, the state and the lifespan |
| `settings.py`, `context.py` | Where settings come from; the app, state and settings dependencies |
| `cli.py` | The commands |
| `asyncdb/` | Django's ORM on async drivers. It imports nothing from the rest, to become a project of its own |

`tests/test_docs.py` runs the examples of these pages and checks what `curl` answers. `tests/test_shop.py` runs
the larger example in development and in production.

`tests/test_asyncdb.py` needs database servers, and skips those it is not given (not in the CI):

```bash
POSTGRESQL=postgres@127.0.0.1:5432 MYSQL=root@127.0.0.1:3306 uv run pytest tests/test_asyncdb.py
```

It runs PostgreSQL with each driver, asyncpg only if it is installed. `PGBOUNCER=host:port`, in transaction mode in
front of the same server, adds the tests of a pooler.

`app.py` uses private parts of nanodjango, which is why its minor version is pinned. `asyncdb` builds on the
adapters of SQLAlchemy for async drivers, pinned for the same reason.
