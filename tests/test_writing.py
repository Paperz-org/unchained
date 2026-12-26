"""pydantic writes what `json` writes, or leaves it."""

import datetime
import json
import random
import uuid
from decimal import Decimal
from enum import IntEnum, StrEnum
from typing import Any

import pytest

from unchained import API
from unchained._writing import ordinary
from unchained.routing import Encoder
from unchained.testing import TestClient


class Number(IntEnum):
    ONE = 1


class Word(StrEnum):
    A = "x"


class Whole(int):
    pass


class Names(dict[str, Any]):
    pass


USUAL: list[Any] = [
    *(None, True, False, 0, -1, 2**64, -(2**70), 10**400, 1.5, 0.1, 1e16, 1e22, 1e-7, 5e-324, -0.0),
    *(float("nan"), float("inf"), float("-inf"), "", "a", "\u00e9", "\u2028", "\x00\x1f\x7f", '"\\/', "None", 'None":'),
]
OTHERS: list[Any] = [
    *("\ud800", Number.ONE, Word.A, Whole(3), Names(a=1), datetime.date(2020, 1, 1), Decimal("1.0"), uuid.UUID(int=1)),
    *({1}, frozenset("a"), b"a", bytearray(b"b"), b"\xff"),
]
KEYS: list[Any] = ["a", "\u00e9", "None", "", 1, 2**70, 1.5, 1e16, True, False]
OTHER_KEYS: list[Any] = [None, float("nan"), float("inf"), float("-inf"), Number.ONE, Word.A, "\ud800"]


def data(chosen: random.Random, depth: int, more: bool) -> Any:
    kind = chosen.random()
    if depth == 0 or kind < 0.4:
        return chosen.choice(USUAL + OTHERS if more else USUAL)
    inside = [data(chosen, depth - 1, more) for _ in range(chosen.randint(0, 3))]
    if kind < 0.7:
        return {chosen.choice(KEYS + OTHER_KEYS if more else KEYS): value for value in inside}
    return tuple(inside) if kind < 0.8 else inside


@pytest.mark.parametrize("more", [False, True])
def test_the_values_of_json(more: bool) -> None:
    chosen, count = random.Random(1), 0
    for _ in range(20_000):
        value = data(chosen, 3, more)
        written = ordinary(value)
        if written is not None:
            count += 1
            # nan is not equal to itself
            assert repr(json.loads(written)) == repr(json.loads(Encoder().encode(value))), value
    assert count > 5000


def test_what_is_left_to_json() -> None:
    inside: list[Any] = []
    inside.append(inside)
    values = [
        Number.ONE,
        Word.A,
        Whole(3),
        Names(a=1),
        datetime.date(2020, 1, 1),
        Decimal(1),
        "\ud800",
        b"\xff",
        inside,
    ]
    assert [ordinary(value) for value in values] == [None] * len(values)
    assert [ordinary({key: 1}) for key in OTHER_KEYS] == [None] * len(OTHER_KEYS)


@pytest.mark.parametrize("response", [None, Any, dict, dict[str, Any]])
@pytest.mark.parametrize("last", [1, datetime.date(2020, 1, 2)])
def test_sets_and_bytes_are_written_next_to_anything(response: Any, last: Any) -> None:
    api = API()
    options = {"response": response} if response else {}
    api.get("/", **options)(lambda: {"a": {1}, "b": b"c", "last": last})
    assert TestClient(api).get("/").json() == {"a": [1], "b": "c", "last": last if last == 1 else "2020-01-02"}


def test_keys_that_json_refuses_are_texts() -> None:
    assert ordinary({(1, 2): 1, b"a": 2}) == b'{"1,2":1,"a":2}'
