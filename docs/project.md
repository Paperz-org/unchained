# From one file to a project

## Use Django apps

The file can stay small while the code lives in regular Django apps, next to it.

```python title="main.py"
from unchained import API, Unchained

app = Unchained(
    api=API(title="Shop", version="1.0"),
    EXTRA_APPS=["books"],
)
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

Settings are Django's, given in capitals to `Unchained(...)`. Commands are Django's too:
`unchained manage makemigrations books`. All of nanodjango is available on `app`: pages with `@app.route`,
templates, static files.

Import from `unchained` rather than `ninja` in the file: ninja can't be imported before there is an app, and
import sorters put it first. `HttpError` and the other everyday names are there, and authentication is in
`unchained.security`. Your apps can import ninja as they like.

## Convert

```bash
unchained convert ../shop --name shop
```

This writes a regular Django project: `settings.py`, `urls.py`, `models.py`, `admin.py`, `views.py` and an
`api.py` with your routes as you wrote them, on `api` instead of `app`. Local packages the file uses are
copied. nanodjango is gone; `unchained` stays for the injection and the CRUD endpoints.

Two things to know:

- Statements at the top of the file that define nothing (a `print`, a call) are left out, with a warning.
- A function that uses `app` itself, such as `app.settings`, stops the conversion: use `django.conf.settings`,
  which also works in one file.

## In an existing project

Unchained needs neither the single file nor the conversion:

```python
from unchained import API

api = API(title="Shop")

urlpatterns = [path("api/", api.urls)]
```

For a lifespan, wrap the application in `asgi.py`: `application = Lifespan(application, function)`, from
`unchained.lifespan`.

## Deploy

`DJANGO_SECRET_KEY=... unchained serve 0.0.0.0:8000` runs a production server. `main:app` is also an
application for any WSGI or ASGI server. Both refuse to start without a secret key.

## The commands find your file

`unchained run` reads `main.py`. For another file, name it (`unchained run shop.py`), set `UNCHAINED_APP`, or
add to `pyproject.toml`:

```toml
[tool.unchained]
app = "shop.py"
```
