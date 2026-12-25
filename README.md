![Unchained](https://raw.githubusercontent.com/Paperz-org/unchained/main/assets/logo.png)

# Unchained

[![PyPI version](https://badge.fury.io/py/unchained.svg)](https://badge.fury.io/py/unchained)

Django's engine with FastAPI's interface. Start with one file, keep the ORM, the admin, the migrations and
the apps, and turn it into a regular Django project the day you want one.

Unchained is thin: [django-ninja](https://django-ninja.dev) runs the API,
[nanodjango](https://nanodjango.dev) runs Django from one file. Unchained joins them and adds what they
don't have: dependency injection, CRUD endpoints, a lifespan, and a conversion that keeps all of it.

## Start

```bash
pip install unchained
```

```python title="main.py"
from typing import Annotated

from django.db import models

from unchained import Depends, Header, Unchained

app = Unchained(ADMIN_URL="admin/")


@app.admin
class Todo(models.Model):
    title = models.CharField(max_length=100)
    done = models.BooleanField(default=False)


app.crud(Todo)


def current_user(x_user: Header[str] = "nobody") -> str:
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

- [Dependency injection](https://github.com/Paperz-org/unchained/blob/main/docs/injection.md)
- [CRUD](https://github.com/Paperz-org/unchained/blob/main/docs/crud.md)
- [From one file to a project](https://github.com/Paperz-org/unchained/blob/main/docs/project.md): Django apps, conversion, deployment
- [Testing](https://github.com/Paperz-org/unchained/blob/main/docs/testing.md)
- [A larger example](https://github.com/Paperz-org/unchained/tree/main/examples/shop), with everything above
