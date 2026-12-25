# Unchained

[![PyPI version](https://badge.fury.io/py/unchained.svg)](https://badge.fury.io/py/unchained)

Django's engine with FastAPI's interface. One file is enough to start, and you keep the ORM, the admin, the
migrations and the apps.

Unchained brings dependency injection, CRUD endpoints, typed settings, shared state and a lifespan to Django.
Inside, the API runs on [django-ninja](https://django-ninja.dev) and the single file on
[nanodjango](https://nanodjango.dev).

## Start

```bash
pip install unchained
```

```python title="main.py"
from typing import Annotated

from django.db import models

from unchained import Depends, Header, Unchained

app = Unchained(title="Todos")


@app.admin
class Todo(models.Model):
    title = models.CharField(max_length=100)
    done = models.BooleanField(default=False)


app.crud(Todo)


def current_user(x_user: Annotated[str, Header()] = "nobody") -> str:
    return x_user


@app.get("/hello")
def hello(user: Annotated[str, Depends(current_user)], excited: bool = False) -> str:
    return f"hello {user}{'!' if excited else ''}"
```

```bash
unchained run
```

This creates the database, asks for an admin account and serves the API (`/api/`), its documentation
(`/api/docs`) and the admin (`/admin/`), reloading as you edit.

```console
$ curl "localhost:8000/api/hello?excited=true" -H "X-User: ann"
"hello ann!"
$ curl localhost:8000/api/todos/ --json '{"title": "read the docs"}'
{"id": 1, "title": "read the docs", "done": false}
$ curl -X PATCH localhost:8000/api/todos/1 --json '{"done": true}'
{"id": 1, "title": "read the docs", "done": true}
$ curl "localhost:8000/api/todos/?done=true"
{"items": [{"id": 1, "title": "read the docs", "done": true}], "count": 1}
```

## Next

- [Dependency injection](injection.md)
- [CRUD](crud.md)
- [Settings, state and lifespan](app.md)
- [Commands](commands.md)
- [Django apps and deployment](project.md)
- [Testing](testing.md)
- [A larger example](https://github.com/Paperz-org/unchained/tree/main/examples/shop), with everything above
