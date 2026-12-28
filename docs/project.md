# Django apps and deployment

## Use Django apps

The file can stay small while the code lives in regular Django apps, next to it.

```python title="main.py"
from unchained import Unchained

app = Unchained(title="Shop", EXTRA_APPS=["books"])
app.include_router("books.api.router", "/books")
```

```python title="books/api.py"
from unchained import Router

router = Router(tags=["books"])


@router.get("/")
def books() -> list[str]:
    return ["Dune"]
```

```console
$ curl localhost:8000/api/books/
["Dune"]
```

`unchained migrations create` covers their models too, once they have a `migrations` folder. HTML pages are
written with `@app.route("/")`.

The admin is at `/admin/`, with the [Jazzmin](https://github.com/farridav/django-jazzmin) theme. Your models are
added with `@app.admin`; those of an app with `app.admin.register(Model)`, and removed with `app.admin.unregister(Model)`.

Import the models of an app below `app = Unchained(...)`: Django needs its settings first.

A user model of your own goes in an app too, with `EXTRA_APPS=["accounts"]` and `AUTH_USER_MODEL="accounts.User"`:
Django needs it before the file is read to the end.

Import from `unchained` rather than `ninja` in the file: ninja can't be imported before there is an app, and
import sorters put it first. `HttpError` and the other everyday names are there, and authentication is in
`unchained.security`. Your apps can import ninja as they like.

## In an existing project

The single file is optional. Injection and CRUD work from the `urls.py` of any Django project:

```python
from unchained import API

api = API(title="Shop")

urlpatterns = [path("api/", api.urls)]
```

## Deploy

```bash
export DJANGO_SECRET_KEY=...
unchained migrations apply      # once for each version, whatever the number of machines
unchained serve 0.0.0.0:8000
```

`serve` gathers the static files and runs uvicorn, with one process. `WEB_CONCURRENCY=4` makes it four, each with its
own state. It never changes the database: it only says which migrations are missing. Write them while you develop, with
`unchained migrations create`, and commit them. `unchained createsuperuser` makes the first account of the admin.

`main:app` is also an application for any WSGI or ASGI server. All refuse to start without a secret key.
With your own server, run `unchained collectstatic` first: the pages of the admin need it.
