"""Related objects found by `prefetch_related` stay lists: whoever looks sees what Django gives."""

import copy
import pickle
import threading
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any
from uuid import uuid4

import pytest
from django.db import connections, models
from django.db.models import Prefetch, query
from django.test.utils import CaptureQueriesContext, isolate_apps

from tests.shelf.models import Author, Book, Tag
from unchained._patches.django import prefetch as prefetch_patch

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def books() -> None:
    tags = [Tag.objects.create(name=name) for name in ("b", "a", "c")]
    for number, name in enumerate(["Ann", "Bob", "Cid"]):
        author = Author.objects.create(name=name)
        for title in range(number):
            Book.objects.create(title=f"{name} {title}", author=author).tags.set(tags[title:])


def names(found: Any) -> list[str]:
    return [str(getattr(one, "name", None) or one.title) for one in found]


def titles() -> Any:
    return Book.objects.order_by("title")


def cached(found: Any) -> Any:
    return found[-1]._prefetched_objects_cache


def added(found: Any) -> Any:
    found[0].tags.add(Tag.objects.create(name="new"))
    return [names(one.tags.all()) for one in found]


def refreshed(found: Any) -> Any:
    found[0].refresh_from_db(fields=["tags"])
    return [names(one.tags.all()) for one in found]


def popped(found: Any) -> Any:
    cache = cached(found)
    return names(cache.pop("tags")), cache.pop("tags", 1), "tags" in cache, len(cache)


def one_popped(found: Any) -> Any:
    name, value = cached(found).popitem()
    return name, names(value)


def missing(found: Any) -> Any:
    with pytest.raises(KeyError):
        cached(found)["other"]
    with pytest.raises(KeyError):
        cached(found).pop("other")
    return cached(found).get("other"), cached(found).get("other", 2), cached(found).setdefault("other", 3)


LOOKS: list[Callable[[Any], Any]] = [
    lambda found: [names(one.tags.all()) for one in found],
    lambda found: [names(one.tags.filter(name="c")) for one in found],
    lambda found: [(one.tags.count(), one.tags.exists(), names([one.tags.first()])) for one in found],
    lambda found: [names(one.tags.all()) for one in found for _ in range(2)],
    lambda found: names(found[0].tags.all()[1:]),
    lambda found: found[0].tags.all() is found[0].tags.get_queryset(),
    lambda found: [names(one.tags.all()) for one in pickle.loads(pickle.dumps(found))],
    lambda found: [names(one.tags.all()) for one in copy.deepcopy(found)],
    lambda found: names(copy.copy(found[0]).tags.all()),
    lambda found: type(pickle.loads(pickle.dumps(cached(found)))),
    lambda found: [names(value) for value in cached(found).values()],
    lambda found: [(name, names(value)) for name, value in cached(found).items()],
    lambda found: [(name, names(value)) for name, value in dict(cached(found)).items()],
    lambda found: [(name, names(value)) for name, value in {**cached(found)}.items()],
    lambda found: [(name, names(value)) for name, value in cached(found).copy().items()],
    lambda found: [(name, names(value)) for name, value in ({} | cached(found)).items()],
    lambda found: [(name, names(value)) for name, value in (cached(found) | {}).items()],
    lambda found: (cached(found) == {}, cached(found) != {}, cached(found) == cached(found), repr(cached(found))),
    lambda found: (list(cached(found)), "tags" in cached(found), names(cached(found).get("tags"))),
    lambda found: names(cached(found).setdefault("tags", 1)),
    lambda found: [sorted(vars(one)) for one in found],
    lambda found: type(cached(found)["tags"]).__name__,
    added,
    refreshed,
    popped,
    one_popped,
    missing,
]


def both(asked: Callable[[], Any], look: Callable[[Any], Any]) -> tuple[Any, Any]:
    """What is seen and asked to the database, here and with Django alone."""

    def one() -> Any:
        with CaptureQueriesContext(connections["default"]) as queries:
            seen = look(list(asked()))
        return seen, [asked["sql"] for asked in queries]

    from django.db import transaction

    def undone() -> Any:
        with transaction.atomic():
            result = one()
            transaction.set_rollback(True)
        return result

    ours = undone()
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(query, "prefetch_one_level", prefetch_patch._django)
        return ours, undone()


@pytest.mark.parametrize("look", LOOKS)
def test_as_django(look: Callable[[Any], Any]) -> None:
    ours, django = both(lambda: titles().prefetch_related("tags"), look)
    assert ours == django


ASKED: dict[str, Callable[[], Any]] = {
    "reverse": lambda: Author.objects.order_by("name").prefetch_related("book_set"),
    "nested": lambda: Author.objects.order_by("name").prefetch_related("book_set__tags"),
    "query": lambda: Author.objects.prefetch_related(Prefetch("book_set", titles().filter(title__endswith="0"))),
    "nested query": lambda: Author.objects.prefetch_related(
        Prefetch("book_set", titles().prefetch_related(Prefetch("tags", Tag.objects.filter(name="c"))))
    ),
    "a list": lambda: Author.objects.prefetch_related(Prefetch("book_set", to_attr="books"), "book_set"),
    "one": lambda: titles().prefetch_related("author__book_set"),
    "many to many, other way": lambda: Tag.objects.order_by("name").prefetch_related("book_set__author"),
    "twice": lambda: titles().prefetch_related("tags").prefetch_related("tags__book_set"),
}


def everything(found: Any, depth: int = 3) -> Any:
    if not depth:
        return []
    return [
        (
            names([one]),
            [
                (name, everything(getattr(one, name).all(), depth - 1), names(getattr(one, name).order_by("pk")))
                for name in ("book_set", "tags")
                if hasattr(one, name)
            ],
            names(getattr(one, "books", [])),
            names([one.author]) + everything([one.author], depth - 1) if isinstance(one, Book) else None,
        )
        for one in found
    ]


@pytest.mark.parametrize("asked", ASKED.values(), ids=ASKED)
def test_each_way_to_ask(asked: Callable[[], Any]) -> None:
    ours, django = both(asked, everything)
    assert ours == django


def test_no_manager_until_it_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    made = []
    relation: Any = Book.tags
    init = relation.related_manager_cls.__init__

    def counted(self: Any, instance: Any = None) -> None:
        made.append(instance)
        init(self, instance)

    monkeypatch.setattr(relation.related_manager_cls, "__init__", counted)
    found = list(titles().prefetch_related("tags"))
    assert len(found) == 3
    assert len(made) == 1  # the one that finds them all
    assert [names(prefetch_patch.related(one, "tags")) for one in found] == [
        ["b", "a", "c"],
        ["b", "a", "c"],
        ["a", "c"],
    ]
    assert len(made) == 1
    list(found[0].tags.all())
    assert names(prefetch_patch.related(found[0], "tags")) == ["b", "a", "c"]


def test_the_same_object_twice() -> None:
    book = titles()[0]
    models.prefetch_related_objects([book, book], "tags")
    assert names(book.tags.all()) == ["b", "a", "c"]


def test_two_threads() -> None:
    """The second one asks while the first makes the query."""
    [book] = titles().prefetch_related("tags")[:1]
    first = book._prefetched_objects_cache
    seen: list[Any] = []
    relation: Any = Book.tags
    get = relation.related_manager_cls.get_queryset
    main = threading.get_ident()

    def slow(self: Any) -> Any:
        if threading.get_ident() == main and not seen:
            thread = threading.Thread(target=lambda: seen.append(names(first["tags"])))
            thread.start()
            thread.join()
        return get(self)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(relation.related_manager_cls, "get_queryset", slow)
        assert names(book.tags.all()) == ["b", "a", "c"]
    assert seen == [["b", "a", "c"]]


@isolate_apps("tests.shelf")
def test_a_model_that_sees_what_is_set() -> None:
    seen: list[str] = []

    class Noted(Book):
        class Meta:
            proxy = True
            app_label = "shelf"

        def __setattr__(self, name: str, value: Any) -> None:
            seen.append(name)
            super().__setattr__(name, value)

    [book] = Noted.objects.prefetch_related("tags")[:1]
    assert "_unchained_prefetched" not in seen
    assert type(vars(book)["_prefetched_objects_cache"]) is dict


def test_a_key_is_converted_once(monkeypatch: pytest.MonkeyPatch) -> None:
    author = Author.objects.create(name="Dan")
    Book.objects.create(title="many", author=author).tags.set(Tag.objects.all())
    convert, converted = models.UUIDField.get_db_prep_value, []

    def told(self: Any, value: Any, connection: Any, prepared: bool = False) -> Any:
        converted.append(value)
        return convert(self, value, connection, prepared)

    found = Book.objects.filter(title="many")
    monkeypatch.setattr(models.UUIDField, "get_db_prep_value", told)
    [book] = found.prefetch_related("tags")
    ours = len(converted)
    converted.clear()
    monkeypatch.setattr(prefetch_patch, "_once", lambda convert, manager: convert)
    [same] = found.prefetch_related("tags")
    assert len(converted) - ours == 2  # it has three tags
    assert names(book.tags.all()) == names(same.tags.all()) == ["b", "a", "c"]


@pytest.mark.parametrize("value", [1, None, [1], {"a": 1}])
def test_any_key_is_converted_as_by_django(value: Any) -> None:
    class Result:
        def __init__(self) -> None:
            self._prefetch_related_val_book_id = value

    results = [Result(), Result()]
    asked = prefetch_patch._once(lambda result: [result._prefetch_related_val_book_id], Book(pk=uuid4()).tags)
    assert [asked(result) for result in results] == [[value], [value]]


def test_a_relation_with_several_columns_is_left_to_django() -> None:
    class Manager:
        through = Book.tags.through
        source_field_name = "id"  # not a relation

    def convert(result: Any) -> Any:
        return result

    assert prefetch_patch._once(convert, Manager()) is convert
    assert prefetch_patch._once(convert, object()) is convert


TENANT: ContextVar[int] = ContextVar("tenant")


class OfTenant(models.Manager[Any]):
    def get_queryset(self) -> Any:
        return super().get_queryset().filter(tenant=TENANT.get())


class OfTenantLater(models.QuerySet[Any]):
    def _chain(self) -> Any:
        found: Any = super()._chain()  # type: ignore[misc]
        found.tenant = TENANT.get()
        return found


@isolate_apps("tests.shelf")
@pytest.mark.parametrize("manager", [OfTenant, OfTenantLater.as_manager, models.Manager.from_queryset(OfTenantLater)])
def test_the_code_of_a_manager_runs_when_it_is_asked(manager: Any) -> None:
    """Later is another moment: the current customer is another one, or none."""

    class Room(models.Model):
        class Meta:
            app_label = "shelf"

    class Seat(models.Model):
        tenant = models.IntegerField()
        room = models.ForeignKey(Room, models.CASCADE, related_name="seats")
        objects = manager()

        class Meta:
            app_label = "shelf"

    room: Any = Room(id=1)
    room._prefetched_objects_cache = {}
    seats = [Seat(id=1, room_id=1, tenant=1)]
    token = TENANT.set(1)
    try:
        prefetcher = room.seats
        found = seats, lambda seat: seat.room_id, lambda one: one.id, False, "seats", False
        prefetcher.get_prefetch_querysets = lambda *_: found
        prefetch_patch._prefetch([room], prefetcher, Prefetch("seats"), 0)
    finally:
        TENANT.reset(token)
    assert [*room.seats.all()] == seats if manager is OfTenant else room._prefetched_objects_cache["seats"].tenant == 1
