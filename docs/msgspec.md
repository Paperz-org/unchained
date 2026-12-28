# Faster JSON with msgspec

A `Schema` is a pydantic model. Where a view reads or writes a lot of JSON, a
[`msgspec.Struct`](https://jcristharif.com/msgspec/structs.html) can take its place:

```console
$ pip install "unchained[msgspec]"
```

## A struct instead of a schema

```python title="main.py"
import msgspec
from unchained import Unchained

app = Unchained()


class Item(msgspec.Struct):
    name: str
    price: float


@app.post("/total")
def total(items: list[Item]) -> dict[str, float]:
    return {"total": sum(item.price for item in items)}


@app.get("/items")
def items() -> list[Item]:
    return [Item("Tea", 4.5)]
```

```console
$ curl localhost:8000/api/items
[{"name": "Tea", "price": 4.5}]
$ curl --json '[{"name": "Tea", "price": "4"}]' localhost:8000/api/total
{"detail": [{"type": "struct", "loc": ["body", "items", 0, "price"], "msg": "Expected `float`, got `str`"}]}
```

The rest does not change: dependencies, the documentation of the API, `@paginate`, and answers made from the objects
and the queries of Django. Schemas and structs can be in the same app, but not one inside the other.

What differs from a schema:

- Values are not converted: `"4"` is not a number.
- Only the first error of a body is reported.
- A struct is for JSON. For a query, a form, headers or cookies, use a `Schema`.
- `by_alias` and `exclude_...` do not apply: a struct has `rename` and `omit_defaults`.

## Everything else

pydantic writes every other answer. To have msgspec write all of them, with or without a schema, choose its renderer:

```python
from unchained import Unchained
from unchained.renderers import MsgspecRenderer

app = Unchained(renderer=MsgspecRenderer())
```

Schemas are still checked by pydantic. The JSON of both is the same but for a few types: a duration of an hour is
`"PT1H"` with pydantic and `"PT3600S"` with msgspec, and bytes are text with pydantic, base64 with msgspec.
