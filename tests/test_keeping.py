"""What is kept, and until when."""

import gc
import weakref
from typing import Any

import pytest
from django.db import models
from django.test.utils import isolate_apps
from pydantic import BaseModel, create_model

from unchained._keeping import of_texts, with_its_class


def test_texts_are_kept_up_to_a_size() -> None:
    asked: list[Any] = []

    @of_texts(count=2, longest=4)
    def read(name: str, value: bytes) -> str:
        asked.append((name, value))
        return name

    for _ in range(3):
        read("ab", b"cd")
        assert read("ab", b"cde") == "ab"  # too long together
    assert asked == [("ab", b"cd"), *[("ab", b"cde")] * 3]
    for name in ("x", "y", "ab"):
        read(name, b"cd")
    assert asked[-3:] == [("x", b"cd"), ("y", b"cd"), ("ab", b"cd")]


@with_its_class
def described(kind: Any, *more: Any) -> list[Any]:
    return [kind.__name__, *more, kind]  # as most answers do, it holds the class


def test_what_is_known_of_a_class_leaves_with_it() -> None:
    kinds = [create_model("One"), create_model("Two", __base__=create_model("Base"))]
    for kind in kinds:
        assert described(kind) is described(kind)
        assert described(kind, 1) is described(kind, 1) is not described(kind)
    seen = [weakref.ref(kind) for kind in kinds]
    del kind, kinds
    gc.collect()
    assert [one() for one in seen] == [None, None]


@isolate_apps("tests.shelf")
def test_every_kind_of_class() -> None:
    class Shelf(models.Model):
        class Meta:
            app_label = "shelf"

    class Schema(BaseModel):
        name: str

    class Below(Schema):
        pass

    for kind in (Shelf, Schema, Below, str, dict):
        assert described(kind) is described(kind)
        assert described(kind)[0] == kind.__name__  # not what its parent has


def test_an_error_is_not_kept() -> None:
    asked = []

    @with_its_class
    def fails(kind: Any) -> None:
        asked.append(kind)
        raise ValueError

    for _ in range(2):
        with pytest.raises(ValueError):
            fails(str)
    assert len(asked) == 2
