"""Answers without a schema, as pydantic writes them."""

import datetime
import uuid
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum, IntEnum
from typing import Any

import pytest
from django.utils.translation import gettext_lazy

from unchained import API, Schema
from unchained.testing import TestClient


class Number(IntEnum):
    ONE = 1


class Word(Enum):
    A = "x"


@dataclass
class Point:
    x: int


class Named(Schema):
    name: str


VALUES: list[tuple[Any, str]] = [
    ({"a": [1, 2.5, None, True, "\u00e9"]}, '{"a":[1,2.5,null,true,"\u00e9"]}'),
    (datetime.datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=datetime.UTC), '"2026-01-02T03:04:05.123456Z"'),
    (datetime.date(2026, 1, 2), '"2026-01-02"'),
    (datetime.timedelta(hours=1), '"PT1H"'),
    ([Decimal("1.50"), uuid.UUID(int=1)], '["1.50","00000000-0000-0000-0000-000000000001"]'),
    ([Number.ONE, Word.A], '[1,"x"]'),
    ([Point(1), Named(name="a")], '[{"x":1},{"name":"a"}]'),
    ({"a": {1}, "b": b"c"}, '{"a":[1],"b":"c"}'),
    ({1: "a"}, '{"1":"a"}'),
    ([float("nan"), float("inf")], "[null,null]"),
    (gettext_lazy("Yes"), '"Yes"'),
]


@pytest.mark.parametrize("response", [None, Any], ids=["not declared", "declared"])
@pytest.mark.parametrize(("value", "expected"), VALUES, ids=range(len(VALUES)))
def test_each_type(response: Any, value: Any, expected: str) -> None:
    api = API()
    options = {"response": response} if response else {}
    api.get("/", **options)(lambda: value)
    assert TestClient(api).get("/").content.decode() == expected


def test_what_has_no_json_is_an_error() -> None:
    api = API()
    api.get("/")(lambda: {"a": object()})
    with pytest.raises(ValueError, match="not JSON serializable"):
        TestClient(api).get("/")
