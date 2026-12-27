# Dependency injection

A dependency is a function. It declares what it needs the way a view does: parameters, headers, a body, the
request, other dependencies. All of it is validated by ninja and shows up in the documentation.

## Declare and use

```python title="main.py"
from typing import Annotated

from unchained import Depends, Header, HttpError, Request, Unchained

app = Unchained()


def current_user(authorization: Annotated[str, Header()]) -> str:
    if not authorization.startswith("Bearer "):
        raise HttpError(401, "Who are you?")
    return authorization.removeprefix("Bearer ")


CurrentUser = Annotated[str, Depends(current_user)]


def audit(user: CurrentUser, request: Request) -> str:
    return f"{user} on {request.path}"


@app.get("/items/{item_id}")
def item(item_id: int, user: CurrentUser, audit: Annotated[str, Depends(audit)]) -> dict[str, object]:
    return {"id": item_id, "user": user, "audit": audit}
```

```console
$ curl localhost:8000/api/items/3 -H "Authorization: Bearer ann"
{"id": 3, "user": "ann", "audit": "ann on /api/items/3"}
$ curl localhost:8000/api/items/3 -H "Authorization: ann"
{"detail": "Who are you?"}
```

- `current_user` runs once per request, however many need it. `Depends(f, use_cache=False)` runs it each time.
- The request is a parameter like another: named `request`, or annotated with `Request`. Leave it out if
  you don't need it.
- A class works too: with `page: Annotated[Page, Depends()]`, `Page` is created from the request.
- Sync and async mix. With an async dependency the view is served async, and sync code runs in Django's
  thread, where the ORM is allowed. Those that follow each other go there together, so a sync one between two
  async ones costs a trip of its own.
- The same parameter name can be read in several places, as long as it is declared the same way everywhere.

## Clean up after the view

What follows a `yield` runs after the view, also when it fails. That makes a transaction:

```python title="main.py"
from collections.abc import Generator
from typing import Annotated

from django.db import transaction

from unchained import Depends, Unchained

app = Unchained()


def one_transaction() -> Generator[None]:
    with transaction.atomic():
        yield


@app.get("/")
def view(_: Annotated[None, Depends(one_transaction)]) -> str:
    return "saved together, or not at all"
```

```console
$ curl localhost:8000/api/
"saved together, or not at all"
```

## What needs no `Depends`

These are recognised by their type, in views and in dependencies:

| Parameter | What it gets |
| --- | --- |
| `request: Request` | The request. `request.query_params()` is everything after the `?` |
| `app: Unchained` | The app |
| `state: MyState` | `app.state`, see [Settings, state and lifespan](app.md) |
| `settings: MySettings` | `app.settings` |

## Read from the request

```python title="main.py"
from typing import Annotated

from unchained import Header, QueryParams, Request, Schema, Unchained

app = Unchained()


class Page(Schema):
    size: int = 10
    tags: list[str] = []


@app.get("/")
def view(
    request: Request,
    page: Annotated[Page, QueryParams()],
    token: Annotated[str | None, Header("X-Token", required=False)],
    q: str = "",
) -> dict[str, object]:
    return {"q": q, "size": page.size, "tags": page.tags, "token": token, "all": len(request.query_params())}
```

```console
$ curl "localhost:8000/api/?q=tea&size=5&tags=a&tags=b" -H "X-Token: abc"
{"q": "tea", "size": 5, "tags": ["a", "b"], "token": "abc", "all": 3}
$ curl localhost:8000/api/
{"q": "", "size": 10, "tags": [], "token": null, "all": 0}
```

A plain parameter such as `q` is a query parameter, or a path parameter if the path names it. A header is
called like its parameter (`x_token` for `X-Token`) unless you give its name. When it is missing, `default=...`
is used, or `None` with `required=False`; otherwise the answer is a 422. `request.json()` is the body as is.

## Your own markers

Subclass `BaseCustom` to read from somewhere else. It knows the name, the type and the default of the parameter:

```python title="main.py"
from typing import Annotated, Any

from unchained import Request, Unchained
from unchained.dependencies import BaseCustom

app = Unchained()


class FromCookie(BaseCustom):
    source = "cookie"

    def __call__(self, request: Request) -> Any:
        if self.param_name in request.COOKIES:
            return self.build(request.COOKIES[self.param_name])
        return self.missing()


@app.get("/")
def view(visits: Annotated[int, FromCookie()] = 0) -> int:
    return visits + 1
```

```console
$ curl localhost:8000/api/ -H "Cookie: visits=4"
5
$ curl localhost:8000/api/
1
```

`build` validates the value as the type of the parameter, `missing` gives the default or answers with a 422.
