"""Several apps in one process, which is what tests do."""

from pathlib import Path

import httpx
import pytest

from .servers import UNCHAINED, ok, probe, run, serving, write

TESTS = Path(__file__).parent

TWO = """
    from typing import Annotated
    from django.db import models
    from unchained import BaseState, Depends, Router, Unchained, UnchainedSettings

    class State(BaseState):
        def __init__(self, name: str) -> None:
            self.name = name

    class Settings(UnchainedSettings):
        size: int = 0

    first = Unchained(title="A", state=State("a"), settings=Settings(size=1))
    second = Unchained(title="B", state=State("b"), settings=Settings(size=2))

    router = Router()

    @router.get("/shared")
    def shared(state: State, settings: Settings, app: Unchained) -> list[object]:
        return [state.name, settings.size, app.title]

    for app in first, second:
        app.include_router(router)

    @first.get("/only")
    def only_first() -> str:
        return "first"

    @second.get("/only")
    async def only_second(state: State) -> str:
        return "second " + state.name

    @first.route("/")
    def home(request):
        return "home of the first"

    @second.route("/")
    def other_home(request):
        return "home of the second"

    @second.lifespan
    def life(app: Unchained):
        app.state.name = "started"
        yield
    """


def test_the_suites_from_before_the_rewrite() -> None:
    """An `Unchained()` for each test, in the same process."""
    folders = [f"tests/{name}" for name in ("functional", "integration", "unit")]
    done = ok(
        "python", "-m", "pytest", "-q", "-n0", "-p", "no:django", "-p", "no:cacheprovider", *folders, cwd=TESTS.parent
    )
    assert "230 passed, 10 xfailed" in done


def test_each_has_its_routes_state_and_settings(tmp_path: Path) -> None:
    write(tmp_path, TWO)
    ask = """
        import asyncio
        from main import first, second
        from unchained.testing import TestAsyncClient, TestClient
        a, b = TestClient(first), TestClient(second)
        result = [
            a.get("/shared").json(), b.get("/shared").json(),
            a.get("/only").json(), asyncio.run(TestAsyncClient(second).get("/only")).json(),
        ]
        """
    assert probe(tmp_path, ask) == [["a", 1, "A"], ["b", 2, "B"], "first", "second b"]


@pytest.mark.parametrize(
    "command",
    [
        ("uvicorn", "main:{}", "--port", "PORT"),
        ("gunicorn", "main:{}", "--bind", "127.0.0.1:PORT"),
        (UNCHAINED, "start", "main:{}", "--port", "PORT", "--no-reload"),
        (UNCHAINED, "run", "main:{}", "127.0.0.1:PORT"),
    ],
    ids=["uvicorn", "gunicorn", "start", "run"],
)
def test_each_is_served_with_its_urls(tmp_path: Path, command: tuple[str, ...]) -> None:
    write(tmp_path, TWO)

    def answers(client: httpx.Client) -> list[str]:
        assert client.get("/admin/").status_code == 302
        assert client.get("/api/docs").status_code == 200
        return [client.get("/").text, *(client.get(f"/api/{name}").text for name in ("shared", "only"))]

    with serving(*(part.format("first") for part in command), cwd=tmp_path) as client:
        assert answers(client) == ["home of the first", '["a", 1, "A"]', '"first"']
    started = "b" if command[0] == "gunicorn" else "started"  # WSGI has no lifespan
    with serving(*(part.format("second") for part in command), cwd=tmp_path) as client:
        assert answers(client) == ["home of the second", f'["{started}", 2, "B"]', f'"second {started}"']


def test_both_served_by_one_process(tmp_path: Path) -> None:
    write(tmp_path, TWO)
    ask = """
        import asyncio, httpx
        from main import first, second

        async def ask():
            async with (
                httpx.AsyncClient(transport=httpx.ASGITransport(first), base_url="http://localhost") as a,
                httpx.AsyncClient(transport=httpx.ASGITransport(second), base_url="http://localhost") as b,
            ):
                answers = await asyncio.gather(*(client.get("/api/shared") for _ in range(20) for client in (a, b)))
                return [answer.json()[0] for answer in answers], [(await client.get("/")).text for client in (a, b)]

        result = asyncio.run(ask())
        """
    answers = probe(tmp_path, ask, PYTHONWARNINGS="ignore")
    assert answers == [["a", "b"] * 20, ["home of the first", "home of the second"]]


def test_django_settings_are_those_of_the_first(tmp_path: Path) -> None:
    write(tmp_path, 'from unchained import Unchained\nUnchained(TIME_ZONE="Europe/Paris")\n')
    same = 'import main; from unchained import Unchained; Unchained(); Unchained(TIME_ZONE="Europe/Paris")'
    ok("python", "-c", same, cwd=tmp_path)
    other = run(
        "python", "-c", 'import main; from unchained import Unchained; Unchained(TIME_ZONE="UTC")', cwd=tmp_path
    )
    assert "TIME_ZONE: Django's settings are shared, give them to the first app" in other.stderr
