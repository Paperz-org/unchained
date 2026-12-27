from typing import Annotated, Any

import pytest
from django.contrib.auth.models import User
from django.db import models
from django.db.models import QuerySet
from django.forms import modelform_factory
from django.test.utils import isolate_apps
from ninja import FilterLookup
from ninja.errors import ConfigError

from tests.shelf.models import Author, Book, Scan, Tag
from unchained import API, FilterSchema, Header, Schema, crud
from unchained.testing import TestClient

pytestmark = pytest.mark.django_db


def client(**options: Any) -> TestClient:
    api = API()
    api.crud(Book, exclude=["secret"], **options)
    return TestClient(api)


@pytest.fixture
def author() -> Author:
    return Author.objects.create(name="Ann")


def test_the_life_of_a_book(author: Author) -> None:
    api, tag = client(), Tag.objects.create(name="new")

    created = api.post("/books/", json={"title": "One", "author_id": author.pk, "tags": [tag.pk], "extra": {"a": [1]}})
    assert created.status_code == 201, created.content
    book = created.json()
    added = book.pop("added")
    assert added
    assert book == {
        "id": str(Book.objects.get().pk),
        "title": "One",
        "author_id": author.pk,
        "tags": [tag.pk],
        "in_print": True,
        "extra": {"a": [1]},
    }

    path = f"/books/{book['id']}"
    changed = api.patch(path, json={"in_print": False, "tags": []})
    assert changed.json() == {**book, "added": added, "in_print": False, "tags": []}
    assert api.get(path).json() == changed.json()
    assert api.get("/books/").json() == {"items": [changed.json()], "count": 1}

    assert api.delete(path).status_code == 204
    assert api.get(path).status_code == 404
    assert api.patch(path, json={}).status_code == 404
    assert api.delete(path).status_code == 404


@pytest.mark.parametrize(
    "payload, loc",
    [
        ({"title": "Taken"}, ["body", "title"]),
        ({"author_id": 99}, ["body", "author_id"]),
        ({"tags": [99]}, ["body", "tags"]),
        ({"title": "forbidden"}, ["body"]),
        ({"title": ""}, ["body", "title"]),
        ({"title": None}, ["body", "title"]),
    ],
)
def test_what_the_model_refuses_is_refused(author: Author, payload: dict[str, Any], loc: list[str]) -> None:
    Book.objects.create(title="Taken", author=author)
    book = Book.objects.create(title="Mine", author=author)
    api = client()

    created = api.post("/books/", json={"title": "New", "author_id": author.pk, **payload})
    assert created.status_code == 422, created.content
    assert created.json()["detail"][0]["loc"][: len(loc)] in (loc, ["body", "payload", *loc[1:]][: len(loc)])

    changed = api.patch(f"/books/{book.pk}", json=payload)
    assert changed.status_code == 422, changed.content
    assert Book.objects.count() == 2


def test_filters_order_and_pages(author: Author) -> None:
    for title in "abc":
        Book.objects.create(title=title, author=author, in_print=title != "b", secret=title)
    api = client()

    def titles(query: str) -> list[str]:
        return [book["title"] for book in api.get(f"/books/?{query}").json()["items"]]

    assert titles("title=a") == ["a"]
    assert titles("in_print=false") == ["b"]
    assert titles("author_id=99") == []
    assert sorted(titles("")) == ["a", "b", "c"]
    assert len(titles("limit=2")) == 2
    # a hidden field can't be guessed through a filter
    assert len(titles("secret=a")) == 3


def test_hidden_fields_cannot_be_written(author: Author) -> None:
    client().post("/books/", json={"title": "One", "author_id": author.pk, "secret": "mine"})
    assert Book.objects.get().secret == "hidden"


def test_a_protected_object_is_a_conflict(author: Author) -> None:
    Book.objects.create(title="One", author=author)
    api = API()
    api.crud(Author)
    answer = TestClient(api).delete(f"/authors/{author.pk}")
    assert answer.status_code == 409
    assert Author.objects.exists()


def test_a_queryset_that_depends_on_the_request(author: Author) -> None:
    mine = Book.objects.create(title="mine", author=author)
    other = Book.objects.create(title="other", author=Author.objects.create(name="Bob"))

    def by(x_author: Annotated[str, Header()]) -> QuerySet[Book]:
        return Book.objects.filter(author__name=x_author)

    api, headers = client(queryset=by), {"X-Author": "Ann"}
    assert [book["title"] for book in api.get("/books/", headers=headers).json()["items"]] == ["mine"]
    assert api.get(f"/books/{mine.pk}", headers=headers).status_code == 200
    for method in (api.get, api.delete):
        assert method(f"/books/{other.pk}", headers=headers).status_code == 404
    assert api.patch(f"/books/{other.pk}", json={}, headers=headers).status_code == 404


def test_a_queryset_is_evaluated_at_each_request(author: Author) -> None:
    api = client(queryset=Book.objects.filter(in_print=True))
    assert api.get("/books/").json()["count"] == 0
    Book.objects.create(title="a", author=author)
    Book.objects.create(title="b", author=author, in_print=False)
    assert api.get("/books/").json()["count"] == 1


def test_operations_and_documentation() -> None:
    api = API()
    api.crud(Book, "/read", operations="R")
    api.crud(Author)
    paths = api.get_openapi_schema(path_prefix="")["paths"]
    assert {path: [*methods] for path, methods in paths.items()} == {
        "/read/": ["get"],
        "/read/{id}": ["get"],
        "/authors/": ["post", "get"],
        "/authors/{id}": ["get", "patch", "delete"],
    }
    schemas = api.get_openapi_schema(path_prefix="")["components"]["schemas"]
    shown = next(schema for name, schema in schemas.items() if name.startswith("BookRead"))
    assert "author_id" in shown["properties"]
    assert paths["/read/{id}"]["get"]["parameters"][0]["schema"]["format"] == "uuid"


def test_own_schemas(author: Author) -> None:
    class Title(Schema):
        title: str

    Book.objects.create(title="One", author=author)
    api = client(read_schema=Title, update_schema=Title)
    book = Book.objects.get()
    assert api.get("/books/").json()["items"] == [{"title": "One"}]
    assert api.patch(f"/books/{book.pk}", json={"title": "Two"}).json() == {"title": "Two"}


@pytest.mark.patches
def test_objects_shown_inside_others_do_not_cost_a_query_each(django_assert_num_queries: Any) -> None:
    class Named(Schema):
        id: int
        name: str

    class Detailed(Schema):
        title: str
        author: Named
        tags: list[Named]

    api = client(read_schema=Detailed)

    def listed(count: int) -> None:
        # the books, their authors, their tags
        with django_assert_num_queries(3):
            items = api.get("/books/").json()["items"]
        assert [(item["author"]["name"], len(item["tags"])) for item in items] == [("Ann", 1)] * count

    def add(title: str) -> None:
        book = Book.objects.create(title=title, author=Author.objects.create(name="Ann"))
        book.tags.add(Tag.objects.create(name="new"))

    add("One")
    listed(1)
    for title in ("Two", "Three", "Four"):
        add(title)
    listed(4)


def test_own_filters(author: Author) -> None:
    class Filters(FilterSchema):
        starts: Annotated[str | None, FilterLookup("title__startswith")] = None

    for title in ("abc", "bcd"):
        Book.objects.create(title=title, author=author)
    api = client(filter_schema=Filters)
    assert [book["title"] for book in api.get("/books/?starts=b&title=abc").json()["items"]] == ["bcd"]


def test_auth() -> None:
    assert client(auth=lambda request: None).get("/books/").status_code == 401
    assert client(auth=lambda request: "someone").get("/books/").status_code == 200


def test_json_can_be_any_json(author: Author) -> None:
    for value in ("text", 3, [1], {"a": None}, True):
        payload = {"title": str(value)[:20], "author_id": author.pk, "extra": value}
        assert client().post("/books/", json=payload).json().get("extra") == value


def test_a_wrong_exclude_is_refused() -> None:
    "a typo would show the field"
    with pytest.raises(ConfigError, match="no field secrte"):
        API().crud(Book, exclude=["secrte"])


def test_files_are_read_only(author: Author) -> None:
    with pytest.raises(ConfigError, match="needs a file"):
        API().crud(Scan)
    api = API()
    api.crud(Scan, operations="RU")
    scan = Scan.objects.create(image="a.png", label="x")
    assert TestClient(api).patch(f"/scans/{scan.pk}", json={"label": "y", "image": "b"}).json()["label"] == "y"
    scan.refresh_from_db()
    assert scan.image.name == "a.png"


def test_users_have_a_password() -> None:
    with pytest.raises(ConfigError, match="password"):
        API().crud(User)
    api = API()
    api.crud(User, exclude=["password"], operations="R")
    User.objects.create(username="ann", password="x")
    assert "password" not in TestClient(api).get("/users/").json()["items"][0]


def test_a_form_is_made_once_for_the_same_fields(author: Author, monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[Any] = []

    def spy(model: Any, fields: list[str]) -> Any:
        made.append(fields)
        return modelform_factory(model, fields=fields)

    monkeypatch.setattr("unchained.crud.modelform_factory", spy)
    crud._form.cache_clear()
    api = client()
    ids = [
        api.post("/books/", json={"title": title, "author_id": author.pk, "tags": []}).json()["id"] for title in "abc"
    ]
    assert made == [["title", "author", "tags"]]
    for title in "de":
        assert api.patch(f"/books/{ids[0]}", json={"title": title}).json()["title"] == title
    assert api.patch(f"/books/{ids[0]}", json={"title": "b"}).status_code == 422
    assert made == [["title", "author", "tags"], ["title"]]


@isolate_apps("tests.shelf")
def test_what_a_form_depends_on_is_read_each_time(author: Author) -> None:
    seen, limited, choices, lengths = ["Ann"], ["Ann", "Bob"], ["One"], [9]

    class Visible(models.Manager[Any]):
        def get_queryset(self) -> QuerySet[Any]:
            return super().get_queryset().filter(name__in=[*seen])

    class Short(models.CharField):
        def formfield(self, **options: Any) -> Any:
            return super().formfield(**{**options, "max_length": lengths[0]})

    class Writer(models.Model):
        name = models.CharField(max_length=20)
        objects = Visible()

        class Meta:
            app_label = "shelf"
            db_table = Author._meta.db_table

    class Novel(models.Model):
        id = models.UUIDField(primary_key=True)
        title = models.CharField(max_length=20, choices=lambda: [(one, one) for one in choices])
        secret = Short(max_length=20)
        author = models.ForeignKey(Writer, models.CASCADE, limit_choices_to=lambda: {"name__in": [*limited]})

        class Meta:
            app_label = "shelf"
            db_table = Book._meta.db_table

    book, bob = Book.objects.create(title="One", author=author), Author.objects.create(name="Bob")
    api = API()
    api.crud(Novel, operations="U")

    def status(**values: Any) -> int:
        return int(TestClient(api).patch(f"/novels/{book.pk}", json=values).status_code)

    assert (status(author_id=author.pk), status(author_id=bob.pk)) == (200, 422)
    seen[:] = ["Bob"]
    assert (status(author_id=author.pk), status(author_id=bob.pk)) == (422, 200)
    limited.clear()
    assert status(author_id=bob.pk) == 422
    assert (status(title="One"), status(title="Two")) == (200, 422)
    choices[:] = ["Two"]
    assert (status(title="One"), status(title="Two")) == (422, 200)
    assert (status(secret="short"), status(secret="much longer")) == (200, 422)
    lengths[0] = 20
    assert status(secret="much longer") == 200
