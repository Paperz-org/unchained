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
| `app.py`, `cli.py` | `Unchained` and the commands: nanodjango's, with the API and the lifespan |
| `convert.py` | nanodjango's converter, with routes and the lifespan |

`tests/test_shop.py` sends the same requests to the example in one file and to its conversion. A new feature
goes in the example, so that it is converted too. `tests/test_docs.py` runs the examples of these pages and
checks what `curl` answers.

`app.py` and `convert.py` use private parts of nanodjango, which is why its minor version is pinned.
