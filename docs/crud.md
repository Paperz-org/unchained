# CRUD

`app.crud(Model)` adds five endpoints: list (with pages and filters), create, get, update (`PATCH`) and
delete. It also exists on `API` and `Router`.

The model stays in charge. Data goes through a Django model form, so unique fields, validators, `clean()`
and missing relations are answered with a 422 that names the field. Deleting something protected is a 409.

## Choose what is reachable

```python title="main.py"
from typing import Annotated

from django.db import models
from django.db.models import QuerySet

from unchained import Header, Unchained

app = Unchained()


class Note(models.Model):
    owner = models.CharField(max_length=50)
    text = models.CharField(max_length=200, unique=True)
    score = models.IntegerField(default=0)


def my_notes(x_user: Annotated[str, Header()]) -> QuerySet[Note]:
    return Note.objects.filter(owner=x_user)


app.crud(Note, operations="CR", exclude=["score"])
app.crud(Note, "/mine", queryset=my_notes, operations="RUD")
```

```console
$ curl localhost:8000/api/notes/ --json '{"owner": "ann", "text": "hi"}'
{"id": 1, "owner": "ann", "text": "hi"}
$ curl localhost:8000/api/notes/ --json '{"owner": "bob", "text": "hi"}'
{"detail": [{"type": "unique", "loc": ["body", "text"], "msg": "Note with this Text already exists."}]}
$ curl localhost:8000/api/mine/1 -H "X-User: ann"
{"id": 1, "owner": "ann", "text": "hi", "score": 0}
$ curl localhost:8000/api/mine/1 -H "X-User: bob"
{"detail": "Not Found: No Note matches the given query."}
$ curl -X DELETE localhost:8000/api/mine/1 -H "X-User: ann"
```

- `exclude` hides fields from answers, input and filters.
- `queryset` is a queryset or a dependency. Reading, updating and deleting stop at what it returns;
  creating doesn't use it.
- `create_schema`, `read_schema`, `update_schema` and `filter_schema` replace the generated schemas.
- Files can be read, not written: JSON has none. Add a route with `UploadedFile`.
- `auth` and `tags` are ninja's.
- Endpoints are open unless you set `auth`, here or on the API. A model with a password is refused until you
  exclude it or give your own schemas.
