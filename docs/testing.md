# Testing

With pytest and [pytest-django](https://pytest-django.readthedocs.io), import the file in `conftest.py`. That
is what configures Django:

```python
import main
```

The database is made from the migrations, which `unchained run` writes for you (or
`unchained manage makemigrations main`).

Then call the API without a server. `override` replaces a dependency:

```python
import pytest
from main import app, current_user

from unchained.testing import TestClient, override


@pytest.mark.django_db
def test_hello():
    with override(current_user, lambda: "ann"):
        assert TestClient(app).get("/hello").json() == "hello ann"
```

The parameters read by the original dependency are still validated, so a required header is still required.
A test can also have an app of its own:

```python
from unchained import Unchained
from unchained.testing import TestClient


def test_an_app():
    app = Unchained()

    @app.get("/hello")
    def hello() -> str:
        return "hello"

    assert TestClient(app).get("/hello").json() == "hello"
```

Each app has its routes, pages, state, settings object and lifespan. Django itself, with its settings, models
and admin, is set up once by the first app; asking the next ones for other Django settings is an error.

For async views, use `TestAsyncClient`.
