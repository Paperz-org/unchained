"""Popular Django packages in a single file: migrated and served like a user would, then used."""

import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from textwrap import dedent

import httpx
import pytest

from .servers import ok, probe, run, serving, write

PASSWORD = "for the tests"  # DJANGO_SUPERUSER_PASSWORD

START = """
from django.db import models
from unchained import Request, Unchained

"""
UVICORN = ("uvicorn", "main:app", "--port", "PORT")
GUNICORN = ("gunicorn", "main:app", "--bind", "127.0.0.1:PORT")
BOOK = """
class Book(models.Model):
    title = models.CharField(max_length=20)
"""


@contextmanager
def site(folder: Path, *source: str, admin: bool = False, server: Sequence[str] = UVICORN) -> Iterator[httpx.Client]:
    write(folder, START + "\n".join(dedent(part) for part in source))
    ok("unchained", "migrations", "create", cwd=folder)
    ok("unchained", "migrations", "apply", cwd=folder)
    if admin:
        ok("unchained", "createsuperuser", "root", "root@example.com", "--noinput", cwd=folder)
        ok("unchained", "collectstatic", cwd=folder)
    with serving(*server, cwd=folder) as client:
        yield client


def log_in(client: httpx.Client, password: str = PASSWORD) -> int:
    client.get("/admin/login/")
    form = {"username": "root", "password": password, "csrfmiddlewaretoken": client.cookies["csrftoken"]}
    return client.post("/admin/login/", data=form).status_code


# middleware


def test_cors_headers(tmp_path: Path) -> None:
    app = """
        app = Unchained(
            EXTRA_APPS=["corsheaders"],
            MIDDLEWARE=lambda default: ["corsheaders.middleware.CorsMiddleware", *default],
            CORS_ALLOWED_ORIGINS=["https://a.example"],
        )

        @app.get("/")
        def view() -> int:
            return 1
        """
    allowed = "access-control-allow-origin"
    with site(tmp_path, app) as client:
        assert client.get("/api/", headers={"Origin": "https://a.example"}).headers[allowed] == "https://a.example"
        assert allowed not in client.get("/api/", headers={"Origin": "https://b.example"}).headers
        asked = {"Origin": "https://a.example", "Access-Control-Request-Method": "GET"}
        assert "access-control-allow-methods" in client.options("/api/", headers=asked).headers


def test_debug_toolbar(tmp_path: Path) -> None:
    app = """
        app = Unchained(
            DEBUG=True,
            INTERNAL_IPS=["127.0.0.1"],
            EXTRA_APPS=["debug_toolbar"],
            MIDDLEWARE=lambda default: ["debug_toolbar.middleware.DebugToolbarMiddleware", *default],
        )

        from django.urls import include

        app.route("__debug__/", include=include("debug_toolbar.urls"))

        @app.route("/")
        def home(request):
            return "<html><body>home</body></html>"
        """
    with site(tmp_path, app) as client:
        assert 'id="djDebug"' in client.get("/").text


def test_htmx(tmp_path: Path) -> None:
    app = """
        app = Unchained(MIDDLEWARE=lambda default: [*default, "django_htmx.middleware.HtmxMiddleware"])

        @app.route("/")
        def home(request):
            return "part" if request.htmx else "page"
        """
    with site(tmp_path, app) as client:
        assert [client.get("/").text, client.get("/", headers={"HX-Request": "true"}).text] == ["page", "part"]


def test_whitenoise(tmp_path: Path) -> None:
    with site(tmp_path, "app = Unchained(WHITENOISE_MAX_AGE=77)", admin=True) as client:
        assert client.get("/static/admin/css/base.css").headers["cache-control"] == "max-age=77, public"


# accounts and permissions


def test_allauth(tmp_path: Path) -> None:
    app = """
        app = Unchained(
            EXTRA_APPS=["allauth", "allauth.account"],
            MIDDLEWARE=lambda default: [*default, "allauth.account.middleware.AccountMiddleware"],
            AUTHENTICATION_BACKENDS=["allauth.account.auth_backends.AuthenticationBackend"],
            ACCOUNT_EMAIL_VERIFICATION="none",
        )

        from django.urls import include
        from unchained.security import django_auth

        app.route("accounts/", include=include("allauth.urls"))

        @app.get("/me", auth=django_auth)
        def me(request: Request) -> str:
            return request.user.username
        """
    with site(tmp_path, app) as client:
        assert client.get("/api/me").status_code == 401
        client.get("/accounts/signup/")
        form = {"username": "ann", "password1": "Xk29fjw!!a", "password2": "Xk29fjw!!a"}
        form["csrfmiddlewaretoken"] = client.cookies["csrftoken"]
        assert client.post("/accounts/signup/", data=form).status_code == 302
        assert client.get("/api/me").json() == "ann"


def test_ninja_jwt(tmp_path: Path) -> None:
    app = """
        app = Unchained(EXTRA_APPS=["ninja_jwt"])

        from ninja_jwt.authentication import JWTAuth
        from ninja_jwt.routers.obtain import obtain_pair_router

        app.include_router(obtain_pair_router, "/token")

        @app.get("/me", auth=JWTAuth())
        def me(request: Request) -> str:
            return request.user.username
        """
    with site(tmp_path, app, admin=True) as client:
        assert client.get("/api/me").status_code == 401
        tokens = client.post("/api/token/pair", json={"username": "root", "password": PASSWORD}).json()
        assert client.get("/api/me", headers={"Authorization": f"Bearer {tokens['access']}"}).json() == "root"


def test_axes(tmp_path: Path) -> None:
    app = """
        app = Unchained(
            EXTRA_APPS=["axes"],
            MIDDLEWARE=lambda default: [*default, "axes.middleware.AxesMiddleware"],
            AUTHENTICATION_BACKENDS=[
                "axes.backends.AxesStandaloneBackend",
                "django.contrib.auth.backends.ModelBackend",
            ],
            AXES_FAILURE_LIMIT=2,
        )
        """
    with site(tmp_path, app, admin=True) as client:
        assert [log_in(client, "wrong"), log_in(client, "wrong"), log_in(client)] == [200, 429, 429]


def test_guardian(tmp_path: Path) -> None:
    app = """
        app = Unchained(
            EXTRA_APPS=["guardian"],
            AUTHENTICATION_BACKENDS=[
                "django.contrib.auth.backends.ModelBackend",
                "guardian.backends.ObjectPermissionBackend",
            ],
        )
        """
    view = """
        @app.get("/")
        def view() -> list[bool]:
            from django.contrib.auth.models import User
            from guardian.shortcuts import assign_perm

            user = User.objects.create(username="ann")
            mine, other = Book.objects.create(title="a"), Book.objects.create(title="b")
            assign_perm("view_book", user, mine)
            return [user.has_perm("main.view_book", book) for book in (mine, other)]
        """
    with site(tmp_path, app, BOOK, view) as client:
        assert client.get("/api/").json() == [True, False]


# models


@pytest.mark.parametrize("server", [UVICORN, GUNICORN], ids=["uvicorn", "gunicorn"])
def test_simple_history_knows_who(tmp_path: Path, server: Sequence[str]) -> None:
    """Its middleware leaves the request in a context: views have to find it, in whatever thread they run."""
    app = """
        app = Unchained(
            EXTRA_APPS=["simple_history"],
            MIDDLEWARE=lambda default: [*default, "simple_history.middleware.HistoryRequestMiddleware"],
        )

        from simple_history.models import HistoricalRecords

        class Book(models.Model):
            title = models.CharField(max_length=20)
            history = HistoricalRecords()

        app.crud(Book)

        @app.post("/async")
        async def create(title: str) -> None:
            await Book.objects.acreate(title=title)

        @app.get("/versions")
        def versions() -> list[list[str | None]]:
            found = Book.history.order_by("history_id")
            return [[version.title, version.history_user and version.history_user.username] for version in found]
        """
    with site(tmp_path, app, admin=True, server=server) as client:
        book = client.post("/api/books/", json={"title": "A"}).json()["id"]
        assert log_in(client) == 302
        client.patch(f"/api/books/{book}", json={"title": "B"})
        client.post("/api/async?title=C")
        assert client.get("/api/versions").json() == [["A", None], ["B", "root"], ["C", "root"]]


def test_reversion(tmp_path: Path) -> None:
    app = """
        app = Unchained(
            EXTRA_APPS=["reversion"],
            MIDDLEWARE=lambda default: [*default, "reversion.middleware.RevisionMiddleware"],
        )
        import reversion
        """
    view = """
        reversion.register(Book)
        app.crud(Book)

        @app.get("/versions")
        def versions() -> int:
            from reversion.models import Version
            return Version.objects.count()
        """
    with site(tmp_path, app, BOOK, view) as client:
        client.post("/api/books/", json={"title": "A"})
        assert client.get("/api/versions").json() == 1


def test_taggit(tmp_path: Path) -> None:
    app = """
        app = Unchained(EXTRA_APPS=["taggit"])

        from taggit.managers import TaggableManager

        class Book(models.Model):
            title = models.CharField(max_length=20)
            tags = TaggableManager()

        app.crud(Book, exclude=["tags"])

        @app.post("/tag/{book_id}")
        def tag(book_id: int, name: str) -> list[str]:
            book = Book.objects.get(id=book_id)
            book.tags.add(name)
            return sorted(book.tags.names())
        """
    with site(tmp_path, app) as client:
        book = client.post("/api/books/", json={"title": "A"}).json()["id"]
        client.post(f"/api/tag/{book}?name=x")
        assert client.post(f"/api/tag/{book}?name=y").json() == ["x", "y"]


def test_mptt(tmp_path: Path) -> None:
    app = """
        app = Unchained(EXTRA_APPS=["mptt"])

        from mptt.models import MPTTModel, TreeForeignKey

        class Part(MPTTModel):
            name = models.CharField(max_length=20)
            parent = TreeForeignKey("self", null=True, on_delete=models.CASCADE, related_name="children")

        app.crud(Part)
        """
    with site(tmp_path, app) as client:
        root = client.post("/api/parts/", json={"name": "root"}).json()
        kid = client.post("/api/parts/", json={"name": "kid", "parent_id": root["id"]}).json()
        assert (kid["parent_id"], kid["level"]) == (root["id"], 1)


def test_polymorphic(tmp_path: Path) -> None:
    app = """
        app = Unchained(EXTRA_APPS=["polymorphic"])

        from polymorphic.models import PolymorphicModel

        class Animal(PolymorphicModel):
            name = models.CharField(max_length=20)

        class Dog(Animal):
            bark = models.CharField(max_length=20)

        app.crud(Animal, operations="R")
        app.crud(Dog)

        @app.get("/kinds")
        def kinds() -> list[str]:
            return [type(animal).__name__ for animal in Animal.objects.all()]
        """
    with site(tmp_path, app) as client:
        client.post("/api/dogs/", json={"name": "Rex", "bark": "loud"})
        assert client.get("/api/kinds").json() == ["Dog"]
        assert client.get("/api/animals/").json()["items"][0]["name"] == "Rex"


def test_modeltranslation(tmp_path: Path) -> None:
    app = """
        app = Unchained(
            LANGUAGES=[("en", "English"), ("fr", "French")],
            LANGUAGE_CODE="en",
            INSTALLED_APPS=lambda default: ["modeltranslation", *default],
            MIDDLEWARE=lambda default: [*default, "django.middleware.locale.LocaleMiddleware"],
        )
        from modeltranslation.translator import TranslationOptions, register
        """
    view = """
        @register(Book)
        class Translated(TranslationOptions):
            fields = ("title",)

        app.crud(Book)

        @app.get("/title")
        def title() -> str:
            return Book.objects.get().title
        """
    with site(tmp_path, app, BOOK, view) as client:
        client.post("/api/books/", json={"title": "Hi", "title_en": "Hi", "title_fr": "Salut"})
        said = [client.get("/api/title", headers={"Accept-Language": code}).json() for code in ("en", "fr")]
        assert said == ["Hi", "Salut"]


def test_model_utils(tmp_path: Path) -> None:
    app = """
        app = Unchained()

        from model_utils import Choices
        from model_utils.fields import StatusField
        from model_utils.models import TimeStampedModel

        class Book(TimeStampedModel):
            STATUS = Choices("draft", "done")
            status = StatusField()

        app.crud(Book)
        """
    with site(tmp_path, app) as client:
        book = client.post("/api/books/", json={}).json()
        assert book["status"] == "draft" and book["created"]


# other ways to serve, and tools


def test_rest_framework_next_to_the_api(tmp_path: Path) -> None:
    app = 'app = Unchained(EXTRA_APPS=["rest_framework"])'
    view = """
        app.crud(Book)

        from django.urls import include
        from rest_framework import routers, serializers, viewsets

        class BookSerializer(serializers.ModelSerializer):
            class Meta:
                model = Book
                fields = "__all__"

        class Books(viewsets.ModelViewSet):
            queryset = Book.objects.all()
            serializer_class = BookSerializer

        router = routers.DefaultRouter()
        router.register("books", Books)
        app.route("drf/", include=include(router.urls))
        """
    with site(tmp_path, app, BOOK, view) as client:
        assert client.post("/drf/books/", json={"title": "Dune"}).status_code == 201
        assert client.get("/api/books/").json()["items"] == client.get("/drf/books/").json()


def test_filter(tmp_path: Path) -> None:
    view = """
        app.crud(Book)

        import django_filters

        class Search(django_filters.FilterSet):
            class Meta:
                model = Book
                fields = {"title": ["contains"]}

        @app.get("/search")
        def search(request: Request) -> list[str]:
            return [book.title for book in Search(request.query_params(), queryset=Book.objects.all()).qs]
        """
    with site(tmp_path, 'app = Unchained(EXTRA_APPS=["django_filters"])', BOOK, view) as client:
        for title in ("Dune", "Emma"):
            client.post("/api/books/", json={"title": title})
        assert client.get("/api/search?title__contains=un").json() == ["Dune"]


def test_import_export(tmp_path: Path) -> None:
    view = """
        from import_export.admin import ImportExportModelAdmin

        app.admin.register(Book, ImportExportModelAdmin)
        """
    with site(tmp_path, 'app = Unchained(EXTRA_APPS=["import_export"])', BOOK, view, admin=True) as client:
        assert log_in(client) == 302
        [page, *_] = re.findall(r'href="(/admin/\w+/book/)"', client.get("/admin/").text)
        assert client.get(f"{page}export/").status_code == 200


def test_storages(tmp_path: Path) -> None:
    app = """
        app = Unchained(STORAGES=lambda default: {
            **default, "default": {"BACKEND": "storages.backends.s3.S3Storage", "OPTIONS": {"bucket_name": "b"}}
        })
        """
    write(tmp_path, START + dedent(app))
    look = """
        import main
        from django.conf import settings
        result = [settings.STORAGES["default"]["OPTIONS"], "staticfiles" in settings.STORAGES]
        """
    assert probe(tmp_path, look) == [{"bucket_name": "b"}, True]


def test_extensions(tmp_path: Path) -> None:
    app = """
        app = Unchained(EXTRA_APPS=["django_extensions"])

        @app.get("/books")
        def books() -> list[str]:
            return []
        """
    write(tmp_path, START + dedent(app))
    urls = ok("unchained", "manage", "show_urls", cwd=tmp_path)
    assert "/api/books" in urls and "/admin/" in urls


def test_channels(tmp_path: Path) -> None:
    app = """
        app = Unchained(EXTRA_APPS=["channels"])

        from channels.generic.websocket import AsyncWebsocketConsumer
        from channels.routing import ProtocolTypeRouter, URLRouter
        from django.urls import path

        class Echo(AsyncWebsocketConsumer):
            async def receive(self, text_data=None, bytes_data=None):
                await self.send(text_data=text_data)

        @app.get("/")
        def view() -> str:
            return "http"

        site = ProtocolTypeRouter({"http": app, "websocket": URLRouter([path("ws/", Echo.as_asgi())])})
        """
    write(tmp_path, START + dedent(app))
    ask = """
        import asyncio, httpx
        from main import site

        async def ask():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(site), base_url="http://localhost") as client:
                http = (await client.get("/api/")).json()
            sent, received = [], [{"type": "websocket.connect"}, {"type": "websocket.receive", "text": "hello"},
                                  {"type": "websocket.disconnect", "code": 1000}]
            async def receive(): return received.pop(0)
            async def send(message): sent.append(message)
            await site({"type": "websocket", "path": "/ws/", "headers": [], "query_string": b""}, receive, send)
            return [http, [message.get("text") for message in sent if message["type"] == "websocket.send"]]

        result = asyncio.run(ask())
        """
    assert probe(tmp_path, ask, PYTHONWARNINGS="ignore") == ["http", ["hello"]]


# the user model, and packages that look for modules in the apps

USER = """
    from django.contrib.auth.models import AbstractUser
    from django.db import models

    class User(AbstractUser):
        nick = models.CharField(max_length=20, default="none")
    """


def test_a_user_model_for_several_packages(tmp_path: Path) -> None:
    write(tmp_path, "", "accounts/migrations/__init__.py")
    write(tmp_path, USER, "accounts/models.py")
    app = """
        app = Unchained(
            AUTH_USER_MODEL="accounts.User",
            EXTRA_APPS=["accounts", "allauth", "allauth.account", "guardian", "simple_history"],
            MIDDLEWARE=lambda default: [*default, "allauth.account.middleware.AccountMiddleware"],
            AUTHENTICATION_BACKENDS=["allauth.account.auth_backends.AuthenticationBackend"],
            ACCOUNT_EMAIL_VERIFICATION="none",
            GUARDIAN_MONKEY_PATCH_USER=False,
        )

        from django.urls import include
        from unchained.security import django_auth

        app.route("accounts/", include=include("allauth.urls"))

        @app.get("/me", auth=django_auth)
        def me(request: Request) -> list[str]:
            return [request.user.username, request.user.nick]
        """
    with site(tmp_path, app) as client:
        client.get("/accounts/signup/")
        form = {"username": "ann", "password1": "Xk29fjw!!a", "password2": "Xk29fjw!!a"}
        form["csrfmiddlewaretoken"] = client.cookies["csrftoken"]
        client.post("/accounts/signup/", data=form)
        assert client.get("/api/me").json() == ["ann", "none"]


def test_a_user_model_in_the_file_is_too_late(tmp_path: Path) -> None:
    write(tmp_path, START + 'app = Unchained(AUTH_USER_MODEL="main.User")\n' + dedent(USER))
    refused = run("unchained", "migrations", "create", cwd=tmp_path)
    assert refused.returncode and "main.User: Django needs the user model before this file" in refused.stderr


def test_modules_found_in_an_app(tmp_path: Path) -> None:
    write(tmp_path, "", "shop/migrations/__init__.py")
    model = "from django.db import models\nclass Item(models.Model):\n    name = models.CharField(max_length=20)\n"
    write(tmp_path, model, "shop/models.py")
    translation = """
        from modeltranslation.translator import TranslationOptions, register
        from .models import Item

        @register(Item)
        class Translated(TranslationOptions):
            fields = ("name",)
        """
    write(tmp_path, translation, "shop/translation.py")
    app = """
        app = Unchained(
            LANGUAGES=[("en", "English"), ("fr", "French")],
            LANGUAGE_CODE="en",
            INSTALLED_APPS=lambda default: ["modeltranslation", *default, "shop"],
        )
        from shop.models import Item

        app.crud(Item)
        """
    with site(tmp_path, app) as client:
        assert client.post("/api/items/", json={"name": "tea", "name_fr": "thé"}).json()["name_fr"] == "thé"


# what guardian revealed


@pytest.mark.parametrize("command", [("migrations", "apply"), ("manage", "migrate")], ids=" ".join)
def test_the_models_of_the_file_have_permissions(tmp_path: Path, command: tuple[str, ...]) -> None:
    write(tmp_path, START + "app = Unchained()\n" + BOOK)
    ok("unchained", "migrations", "create", cwd=tmp_path)
    ok("unchained", *command, cwd=tmp_path)
    look = """
        import main
        from django.contrib.auth.models import Permission
        found = Permission.objects.filter(content_type__app_label="main")
        result = sorted(found.values_list("codename", flat=True))
        """
    assert probe(tmp_path, look) == ["add_book", "change_book", "delete_book", "view_book"]


def test_a_member_of_the_staff_with_one_permission(tmp_path: Path) -> None:
    view = """
        app.admin.register(Book)

        @app.post("/allow")
        def allow() -> None:
            from django.contrib.auth.models import Permission, User

            user = User.objects.get()
            user.is_superuser = False
            user.save()
            user.user_permissions.add(Permission.objects.get(codename="view_book"))
        """
    with site(tmp_path, "app = Unchained()", BOOK, view, admin=True) as client:
        client.post("/api/allow")
        assert log_in(client) == 302
        assert [client.get(f"/admin/main/book/{page}").status_code for page in ("", "add/")] == [200, 403]
