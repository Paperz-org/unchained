"""The same views, served by unchained and by a bare Django project with django-ninja: the same answers."""

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from .servers import serving, write

VIEWS = """
    from django.http import FileResponse, HttpResponse, HttpResponseRedirect, JsonResponse, StreamingHttpResponse
    from django.views.decorators.csrf import csrf_exempt
    from ninja import File, Schema, UploadedFile
    from ninja.errors import HttpError

    class Thing(Schema):
        name: str
        price: float = 1

    def home(request):
        return HttpResponse("home " + request.GET.get("a", ""))

    def number(request, n):
        return HttpResponse(str(n + 1))

    def word(request, word):
        return HttpResponse(repr(word))

    def method(request):
        return HttpResponse(request.method)

    @csrf_exempt
    def form(request):
        files = {name: file.read().decode() for name, file in request.FILES.items()}
        return JsonResponse({"post": dict(request.POST), "files": files})

    def go(request):
        return HttpResponseRedirect("/method")

    def cookies(request):
        response = HttpResponse("c")
        response.set_cookie("a", "1", max_age=0)
        response.set_cookie("b", "2 é;", httponly=True, samesite="Lax")
        response.delete_cookie("d")
        return response

    def headers(request):
        response = HttpResponse("h")
        response["X-Accent"] = "caf\\xe9"
        response["X-Far"] = "\\u4f60"
        return response

    def meta(request):
        kept = {"QUERY_STRING", "REQUEST_METHOD", "SCRIPT_NAME", "PATH_INFO", "CONTENT_TYPE", "CONTENT_LENGTH"}
        found = {name: str(value) for name, value in request.META.items() if name in kept or name[:5] == "HTTP_"}
        return JsonResponse({**found, "secure": request.is_secure(), "path": request.get_full_path()})

    def file(request):
        return FileResponse(open(__file__, "rb"), filename="views.py")

    def stream(request):
        return StreamingHttpResponse((f"{n}" for n in range(5)), content_type="text/plain")

    def boom(request):
        raise RuntimeError("on purpose")

    async def thing(request, id: int, q: str = ""):
        return {"id": id, "q": q, "é": "ü"}

    def put(request, id: int, thing: Thing):
        return thing

    async def many(request, things: list[Thing]):
        return things

    def upload(request, file: UploadedFile = File(...)):
        return {"size": file.size, "name": file.name}

    async def teapot(request):
        raise HttpError(418, "tea")

    async def crash(request):
        raise RuntimeError("on purpose")

    ROUTES = {
        "": home, "number/<int:n>/": number, "word/<word>": word, "method": method, "form": form, "go": go,
        "cookies": cookies, "headers": headers, "meta": meta, "file": file, "stream": stream, "boom": boom,
    }

    def add_to(api):
        api.get("/things/{id}")(thing)
        api.put("/things/{id}", response=Thing)(put)
        api.post("/things", response=list[Thing])(many)
        api.post("/upload")(upload)
        api.get("/teapot")(teapot)
        api.get("/crash")(crash)
"""
OURS = """
    from unchained import Unchained

    app = Unchained(ALLOWED_HOSTS=["*"])

    import views

    for path, view in views.ROUTES.items():
        app.route("/" + path)(view)
    views.add_to(app)
"""
DJANGO = """
    import sys
    from django.conf import settings

    settings.configure(
        SECRET_KEY="for the tests", ALLOWED_HOSTS=["*"], ROOT_URLCONF="bare", USE_TZ=True,
        INSTALLED_APPS=[f"django.contrib.{name}" for name in ("auth", "contenttypes", "sessions", "messages")],
        MIDDLEWARE=[
            "django.middleware.security.SecurityMiddleware",
            "django.contrib.sessions.middleware.SessionMiddleware",
            "django.middleware.common.CommonMiddleware",
            "django.middleware.csrf.CsrfViewMiddleware",
            "django.contrib.auth.middleware.AuthenticationMiddleware",
            "django.contrib.messages.middleware.MessageMiddleware",
            "django.middleware.clickjacking.XFrameOptionsMiddleware",
        ],
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    )
    from django.core.asgi import get_asgi_application

    app = get_asgi_application()

    import views
    from django.urls import path
    from ninja import NinjaAPI

    api = NinjaAPI()
    views.add_to(api)
    urlpatterns = [*(path(at, view) for at, view in views.ROUTES.items()), path("api/", api.urls)]
"""
JSON = {"Content-Type": "application/json"}
FORM = {"Content-Type": "application/x-www-form-urlencoded"}
PARTS = {"Content-Type": "multipart/form-data; boundary=b"}
FILE = b'--b\r\nContent-Disposition: form-data; name="file"; filename="t"\r\n\r\nhello\r\n--b--\r\n'

ASKED: list[tuple[str, str, bytes, dict[str, str]]] = [
    *(
        ("GET", path, b"", {})
        for path in (
            *("/", "/?a=1&a=2", "//", "/method", "/method/", "/go", "/cookies", "/headers", "/file", "/stream"),
            *("/number/4/", "/number/x/", "/number/4", "/boom", "/nothing", "/meta?x=1&y=%C3%A9"),
            *(
                "/word/a%20b",
                "/word/a%2Fb",
                "/word/%C3%A9",
                "/word/%FF",
                "/w%6Frd/a",
                "/word//a",
                "/word/",
                "/word/a+b",
            ),
            *("/api/things/7?q=a+b", "/api/things/x", "/api/things/", "/api/teapot", "/api/crash", "/api/nothing"),
        )
    ),
    *(
        (method, path, b"", {})
        for method in ("HEAD", "OPTIONS", "POST", "DELETE", "PROPFIND")
        for path in ("/method", "/nothing", "/number/4", "/api/things/7")
    ),
    ("HEAD", "/stream", b"", {}),
    ("GET", "/meta", b"", {"X-Forwarded-Proto": "https", "X-A": "b", "Cookie": 'sid=5; other="a b"'}),
    ("PUT", "/api/things/1", b'{"name": "a", "price": 2}', JSON),
    ("PUT", "/api/things/1", b'{"price": "x"}', JSON),
    ("PUT", "/api/things/1", b"{oops", JSON),
    ("PUT", "/api/things/1", b"", JSON),
    ("POST", "/api/things", b'[{"name": "a"}, {"name": "b"}]', JSON),
    ("POST", "/api/things", b"\xff", JSON),
    ("POST", "/api/things", b'[{"name": "' + b"a" * 3_000_000 + b'"}]', JSON),
    ("POST", "/api/upload", FILE, PARTS),
    ("POST", "/api/upload", b"bad", PARTS),
    ("POST", "/api/upload", FILE.replace(b"hello", b"h" * 3_000_000), PARTS),
    ("POST", "/form", b"a=1&a=2&b=%C3%A9", FORM),
    ("POST", "/form", FILE, PARTS),
    ("POST", "/form", b"a=1", {"Content-Type": FORM["Content-Type"] + "; charset=nope"}),
]


@pytest.fixture(scope="module")
def both(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[httpx.Client, httpx.Client]]:
    folder: Path = tmp_path_factory.mktemp("same")
    for name, source in {"views.py": VIEWS, "main.py": OURS, "bare.py": DJANGO}.items():
        write(folder, source, name)
    seed = {"PYTHONHASHSEED": "0"}  # ninja writes the methods of `Allow` in the order of a set
    command = ("uvicorn", "--port", "PORT", "--log-level", "warning")
    with (
        serving(*command, "main:app", cwd=folder, **seed) as ours,
        serving(*command, "bare:app", cwd=folder, **seed) as django,
    ):
        yield ours, django


def answer(client: httpx.Client, method: str, path: str, body: bytes, headers: dict[str, str]) -> Any:
    url = httpx.URL(client.base_url, raw_path=path.encode())
    found = client.build_request(method, url, content=body, headers={"Host": "tests", **headers})
    response = client.send(found)
    client.cookies.clear()
    kept = sorted((name, value) for name, value in response.headers.raw if name.lower() not in (b"date", b"server"))
    content: Any = response.content
    if content and response.headers.get("content-type", "").startswith("application/json"):
        # the same values: pydantic writes them without spaces, and é as it is
        assert response.headers["content-length"] == str(len(content))
        kept = [(name, value) for name, value in kept if name != b"content-length"]
        content = json.loads(content)
    return (
        response.status_code,
        [(name, re.sub(rb"expires=[^;]+", b"", value)) for name, value in kept],
        content,
    )


@pytest.mark.parametrize("asked", ASKED, ids=lambda asked: f"{asked[0]} {asked[1]} {asked[2][:12]!r}")
def test_the_same_answer(both: tuple[httpx.Client, httpx.Client], asked: Any) -> None:
    ours, django = both
    assert answer(ours, *asked) == answer(django, *asked)
