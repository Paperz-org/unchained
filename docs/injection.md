# Dependency injection

A dependency is a function. It declares what it needs the way a view does: parameters, headers, a body, the
request, other dependencies. All of it is validated by ninja and shows up in the documentation.

## Declare and use

```python title="main.py"
from typing import Annotated

from unchained import Depends, Header, HttpError, Request, Unchained

app = Unchained()


def current_user(authorization: Header[str]) -> str:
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
  thread, where the ORM is allowed.
- The same parameter name can be read in several places, as long as it is declared the same way everywhere.

## Clean up after the view

What follows a `yield` runs after the view, also when it fails. In a dependency, that makes a transaction;
in `app.lifespan`, it is what starts and stops with the server.

```python title="main.py"
from collections.abc import AsyncGenerator, Generator
from typing import Annotated

from django.db import transaction

from unchained import Depends, State, Unchained

app = Unchained()


@app.lifespan
async def lifespan() -> AsyncGenerator[dict[str, str]]:
    yield {"model": "loaded once"}


def one_transaction() -> Generator[None]:
    with transaction.atomic():
        yield


@app.get("/")
def view(state: State, _: Annotated[None, Depends(one_transaction)]) -> str:
    return state["model"]
```

```console
$ curl localhost:8000/api/
"loaded once"
```

What the lifespan yields is what `State` gives. It needs an ASGI server, which `unchained run` and
`unchained serve` choose by themselves.
