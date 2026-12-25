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
        assert TestClient(app.api).get("/hello").json() == "hello ann"
```

The parameters read by the original dependency are still validated, so a required header is still required.
For async views, use `TestAsyncClient`.
