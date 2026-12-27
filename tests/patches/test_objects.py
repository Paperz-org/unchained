"""`Model(...)`: the same object, or the same error, as with the code of Django, which is only left when it can be."""

import datetime
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from django.core.files.base import ContentFile
from django.db import models
from django.db.models import DEFERRED, F, Value
from django.db.models.functions import Lower, Now
from django.db.models.signals import post_init, pre_init
from django.test.utils import isolate_apps

from unchained._patches.django import models as models_patch

DJANGO = models_patch._init


class Upper:
    """A descriptor that changes what it is given."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __set__(self, instance: Any, value: Any) -> None:
        instance.__dict__[self.name] = value and value.upper()


class UpperField(models.CharField):
    def contribute_to_class(self, cls: Any, name: str, private_only: bool = False) -> None:
        super().contribute_to_class(cls, name, private_only)
        setattr(cls, name, Upper(name))


class NoDescriptor(models.CharField):
    """The class of the model does not have its name."""

    def contribute_to_class(self, cls: Any, name: str, private_only: bool = False) -> None:
        super().contribute_to_class(cls, name, private_only)
        delattr(cls, name)


class OwnDefault(models.CharField):
    def get_default(self) -> Any:
        return "own"


@pytest.fixture(scope="module")
def made() -> Iterator[Any]:
    with isolate_apps("tests.shelf"):

        class Base(models.Model):
            class Meta:
                app_label = "shelf"
                abstract = True

        class Team(Base):
            code = models.CharField(max_length=9, unique=True)

        class Paper(Base):
            title = models.CharField(max_length=9)
            maybe = models.CharField(max_length=9, null=True)
            pages = models.IntegerField()
            kind = models.CharField(max_length=9, default="a")
            data = models.JSONField(default=dict)
            number = models.IntegerField(default=lambda: 5)
            own = OwnDefault(max_length=9)
            at = models.DateTimeField(auto_now_add=True)
            team = models.ForeignKey(Team, models.CASCADE, null=True)
            by_code = models.ForeignKey(Team, models.CASCADE, to_field="code", related_name="+", default="x")
            only = models.OneToOneField(Team, models.CASCADE, related_name="paper")

            @property
            def loud(self) -> str:
                return self.title.upper()

            @loud.setter
            def loud(self, value: str) -> None:
                self.title = value.lower()

            @property
            def fixed(self) -> int:
                return 1

        class Proxy(Paper):
            class Meta:
                app_label = "shelf"
                proxy = True

        class Child(Paper):
            more = models.IntegerField(default=1)

            class Meta:
                app_label = "shelf"

        class Database(Base):
            name = models.CharField(max_length=9, db_default="a")
            at = models.DateTimeField(db_default=Now())
            low = models.GeneratedField(
                expression=Lower("name"), output_field=models.CharField(max_length=9), db_persist=True
            )

        class Files(Base):
            name = models.CharField(max_length=9)
            file = models.FileField()

        class Own(Base):
            name = UpperField(max_length=9)

        class Hidden(Base):
            name = NoDescriptor(max_length=9)

        class Setting(Base):
            name = models.CharField(max_length=9)

            def __setattr__(self, name: str, value: Any) -> None:
                super().__setattr__(name, f"{value}!" if name == "name" else value)

        class Initial(Base):
            name = models.CharField(max_length=9)

            def __init__(self, *args: Any, more: str = "", **values: Any) -> None:
                self.before = more
                super().__init__(*args, **values)
                self.name += more

        class After:
            def __init__(self) -> None:
                self.after = True

        class Mixed(models.Model, After):
            name = models.CharField(max_length=9)

            class Meta:
                app_label = "shelf"

        class Pair(Base):
            pk = models.CompositePrimaryKey("one", "two")
            one = models.IntegerField()
            two = models.IntegerField(default=2)

        yield SimpleNamespace(**{name: one for name, one in locals().items() if isinstance(one, type)})


def told(value: Any) -> Any:
    """An object as a value that can be compared: its attributes in their order, and its state."""
    if not isinstance(value, models.Model):
        return type(value), repr(value).partition(" at 0x")[0]
    state = {**vars(value._state)}
    cached = {name: id(one) for name, one in state.pop("fields_cache", {}).items()}
    return type(value), [(name, told(one)) for name, one in vars(value).items() if name != "_state"], state, cached


def attempt(how: Any, kind: Any, *args: Any, **values: Any) -> Any:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(models.Model, "__init__", how)
        try:
            return told(kind(*args, **values))
        except Exception as error:  # noqa: BLE001 - the same error is expected
            return type(error), str(error)


@pytest.fixture
def left(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The models whose objects are made by Django."""
    seen: list[Any] = []
    django_init = models_patch._init

    def spy(self: Any, *args: Any, **values: Any) -> None:
        seen.append(type(self).__name__)
        django_init(self, *args, **values)

    monkeypatch.setattr(models_patch, "_init", spy)
    return seen


def same(kind: Any, *args: Any, **values: Any) -> Any:
    ours = attempt(models_patch._new_init, kind, *args, **values)
    assert ours == attempt(DJANGO, kind, *args, **values)
    return ours


def test_values_are_stored(made: Any, left: list[Any]) -> None:
    when = datetime.datetime(2026, 1, 1)
    for kind in (made.Paper, made.Proxy, made.Child):
        same(kind)
        same(kind, pages=3, title="b", data=None, number=None, at=when, id=7)
        same(kind, title=F("maybe"), pages=Value(3), data=Value(None, models.JSONField()))
        same(kind, team_id=3, by_code_id="y", only_id=None)
        same(kind, title=3, pages="not a number", team_id="x")
    same(made.Database)
    same(made.Database, name="b", at=when)
    same(made.Pair, one=1)
    assert left == []


def test_related_objects(made: Any, left: list[Any]) -> None:
    team, unsaved = made.Team(id=3, code="c"), made.Team(code="new")
    for one in (team, unsaved, None):
        for name in ("team", "by_code", "only"):
            same(made.Paper, **{name: one})
        same(made.Child, only=one, title="a", team=team, by_code=one)
    assert same(made.Paper, team=made.Paper())[0] is ValueError
    assert same(made.Paper, only=5, team="x")[0] is ValueError
    assert left == []
    paper = made.Paper(only=team)
    assert team.paper is paper and paper.only is team and paper.only_id == 3


def test_left_to_django(made: Any, left: list[Any]) -> None:
    team = made.Team(id=3, code="c")
    cases: list[tuple[Any, tuple[Any, ...], dict[str, Any]]] = [
        (made.Paper, (1, "title"), {}),
        (made.Paper, (1, "title"), {"pages": 3}),
        (made.Paper, (1, "title"), {"title": "again"}),
        (made.Paper, tuple(range(40)), {}),
        (made.Paper, (), {"title": DEFERRED, "pages": 3}),
        (made.Paper, (), {"loud": "ABC"}),
        (made.Paper, (), {"fixed": 3}),
        (made.Paper, (), {"unknown": 3, "other": 4}),
        (made.Paper, (), {"team": team, "team_id": 5}),
        (made.Paper, (), {"pk": 5}),
        (made.Pair, (), {"pk": (1, 2)}),
        (made.Child, (), {"paper_ptr": made.Paper(id=4)}),
        (made.Database, (), {"low": "x"}),
        (made.Files, (), {"name": "a", "file": "b.txt"}),
        (made.Files, (), {}),
        (made.Own, (), {"name": "a"}),
        (made.Hidden, (), {"name": "a"}),
        (made.Setting, (), {"name": "a"}),
        (made.Mixed, (), {"name": "a"}),
        (made.Base, (), {}),
    ]
    for kind, args, values in cases:
        left.clear()
        same(kind, *args, **values)
        assert left, (kind, args, values)
    file = ContentFile(b"a", name="a.txt")
    assert made.Files(file=file).file.name == "a.txt"


def test_a_model_with_its_own_init(made: Any, left: list[Any]) -> None:
    same(made.Initial, name="a", more="b")
    same(made.Initial, name="a", unknown="b")
    assert left == ["Initial"]


@pytest.mark.parametrize("signal", [pre_init, post_init])
def test_signals(made: Any, signal: Any) -> None:
    seen: list[Any] = []

    def receive(sender: Any, **given: Any) -> None:
        seen.append((sender, given.get("args"), given.get("kwargs"), given.get("instance") and given["instance"].code))

    same(made.Team, code="a")
    signal.connect(receive, sender=made.Team)
    try:
        same(made.Team, code="a")
        same(made.Paper, title="a")
    finally:
        signal.disconnect(receive, sender=made.Team)
    assert len(seen) == 2 and seen[0] == seen[1]


def test_a_default_is_asked_once_and_only_when_needed(made: Any) -> None:
    asked: list[int] = []

    def ask() -> int:
        asked.append(1)
        return len(asked)

    with isolate_apps("tests.shelf"):

        class Counted(models.Model):
            number = models.IntegerField(default=ask)
            data = models.JSONField(default=list)

            class Meta:
                app_label = "shelf"

        assert [Counted().number, Counted(number=9).number, Counted().number] == [1, 9, 2]
        assert Counted().data is not Counted().data


def test_a_model_that_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    with isolate_apps("tests.shelf"):

        class Changing(models.Model):
            name = models.CharField(max_length=9, default="a")

            class Meta:
                app_label = "shelf"

        same(Changing)
        field: Any = Changing._meta.get_field("name")
        monkeypatch.setattr(field, "default", "b")
        same(Changing)
        assert Changing().name == "b"
        same(Changing, more=3)
        Changing.add_to_class("more", models.IntegerField(default=2))
        same(Changing)
        same(Changing, more=3)
        assert vars(Changing())["more"] == 2
