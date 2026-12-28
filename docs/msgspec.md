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
- The values of a struct that you made are not checked when it is answered: `Item(name=3, price=1.0)` is sent with
  `"name": 3`. What comes from Django or from a dictionary is checked.

Only the declared fields are sent, as with a schema. If a class in the answer has subclasses, the structs that you made are
copied to leave other fields out, which takes longer. `__post_init__` then runs a second time.

## Values without a schema

pydantic writes every other answer. msgspec is about twice as fast for large values without a schema: a `dict`, `Any`,
or an answer that is not declared. To have it write them, choose its renderer:

```python
from unchained import Unchained
from unchained.renderers import MsgspecRenderer

app = Unchained(renderer=MsgspecRenderer())
```

Who writes an answer depends on what is declared:

| Declared | By default | With `MsgspecRenderer` |
|---|---|---|
| a struct | msgspec | msgspec |
| a `Schema` | pydantic | pydantic |
| `dict`, `Any`, nothing | pydantic | msgspec |

A schema is always written by pydantic, so its serializers and its options work the same with both.

The two write a few types in another way:

| Value | pydantic | msgspec |
|---|---|---|
| a duration of an hour | `"PT1H"` | `"PT3600S"` |
| the bytes `b"a"` | `"a"` | `"YQ=="` |

What msgspec does not know is turned into plain values by pydantic first: schemas, translated texts, subclasses of
`str` or `int`. Two things are errors:

- `None` or a boolean as the key of a dictionary, with msgspec.
- Half of a surrogate pair in a text, such as `"\ud800"`, with both. JSON sent by a client can have one.
