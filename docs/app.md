# Settings, state and lifespan

A view or a dependency gets the settings, the state or the app by asking for its type. No `Depends` needed.

## Settings

Subclass `UnchainedSettings`. Fields are read from `UNCHAINED_*` variables, then from `.env`, and checked when
the app starts.

```python title="main.py"
from unchained import Unchained, UnchainedSettings


class Settings(UnchainedSettings):
    payment_key: str = "test"
    limits: dict[str, int] = {"day": 10}
    TIME_ZONE: str = "Europe/Paris"


app = Unchained(settings=Settings())


@app.get("/settings")
def view(settings: Settings) -> dict[str, object]:
    return {
        "key": settings.payment_key,
        "limits": settings.limits,
        "zone": settings.django.TIME_ZONE,
    }
```

```console
$ curl localhost:8000/api/settings
{"key": "test", "limits": {"day": 10}, "zone": "Europe/Paris"}
```

- `UNCHAINED_PAYMENT_KEY=...` sets `payment_key`, `UNCHAINED_LIMITS__DAY=3` a value inside `limits`.
- Fields in capitals are also given to Django: here, `UNCHAINED_TIME_ZONE` sets Django's time zone.
- Django's own settings are on `settings.django`. They can also be given in the code, which wins:
  `Unchained(TIME_ZONE="UTC")`. A function changes the default:
  `Unchained(MIDDLEWARE=lambda default: [*default, "shop.middleware.log"])`.
- With an async server, the default middleware need no thread, unless there is something to wait for: a session to
  save, a form to check. A sync middleware you add takes one, and then all of them cross to it together. Async
  middleware, such as django-cors-headers, keep it free, and so does
  [one that says it never waits](patches.md#middleware-that-never-waits).

Settings can live in a module, named by `UNCHAINED_SETTINGS_MODULE` in the environment or in `.env`:

```python title="config.py"
from unchained.settings import DefaultDjangoSettings, UnchainedSettings


class Settings(UnchainedSettings):
    payment_key: str


class Django(DefaultDjangoSettings):
    INSTALLED_APPS = ["shop"]


DJANGO_LANGUAGE_CODE = "fr"
```

`DefaultDjangoSettings` adds to the lists and dicts of the defaults, `BaseDjangoSettings` replaces them.

## State and lifespan

`app.state` is what the requests share, such as a connection pool. The lifespan fills it before the first
request, and what follows its `yield` runs when the server stops.

```python title="main.py"
from collections.abc import AsyncGenerator

from unchained import BaseState, Unchained


class State(BaseState):
    model: str


app = Unchained(state=State())


@app.lifespan
async def lifespan() -> AsyncGenerator[None]:
    app.state.model = "loaded once"
    yield


@app.get("/")
def view(state: State) -> str:
    return state.model
```

```console
$ curl localhost:8000/api/
"loaded once"
```

The lifespan can be sync, and written before the app: `Unchained(lifespan=start)`, where `start` takes the app
as its parameter. Each server process has its own state.
