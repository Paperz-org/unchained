"""Where settings, state and the app come from, and how a view gets them."""

from pathlib import Path

from tests.servers import probe, run, serving, write

APP = """
    from unchained import Unchained, UnchainedSettings

    class Settings(UnchainedSettings):
        api_key: str = "none"
        limits: dict[str, int] = {}
        TIME_ZONE: str = "UTC"

    app = Unchained(settings=Settings())

    @app.get("/")
    def view(settings: Settings, same: Unchained) -> list[object]:
        return [settings.api_key, settings.limits, settings.django.TIME_ZONE, same.settings is settings]
    """
ASK = """
    from main import app
    from unchained.testing import TestClient
    result = TestClient(app.api).get("/").json()
    """


def test_defaults(tmp_path: Path) -> None:
    write(tmp_path, APP)
    assert probe(tmp_path, ASK) == ["none", {}, "UTC", True]


def test_the_app_settings_and_state_by_type_down_to_the_dependencies(tmp_path: Path) -> None:
    write(
        tmp_path,
        """
        from typing import Annotated
        from unchained import BaseState, Depends, Unchained, UnchainedSettings

        class Settings(UnchainedSettings):
            name: str = "shop"

        class State(BaseState):
            count: int = 3

        app = Unchained(settings=Settings(), state=State())

        def below(settings: UnchainedSettings, state: State, any_name: Unchained[State, Settings]) -> list[object]:
            return [settings is app.settings, state is app.state, any_name is app]

        @app.get("/")
        async def view(found: Annotated[list[object], Depends(below)], s: Settings, base: BaseState) -> list[object]:
            return [*found, s.name, base is app.state]
        """,
    )
    ask = """
        import asyncio
        from main import app
        from unchained.testing import TestAsyncClient
        schema = app.api.get_openapi_schema(path_prefix="")["paths"]["/"]["get"]
        result = asyncio.run(TestAsyncClient(app.api).get("/")).json(), schema["parameters"], "requestBody" in schema
        """
    assert probe(tmp_path, ask) == [[True, True, True, "shop", True], [], False]


def test_from_the_environment(tmp_path: Path) -> None:
    write(tmp_path, APP)
    env = {"UNCHAINED_API_KEY": "k", "UNCHAINED_LIMITS__DAY": "3", "UNCHAINED_TIME_ZONE": "Europe/Paris"}
    assert probe(tmp_path, ASK, **env) == ["k", {"day": 3}, "Europe/Paris", True]


def test_from_a_dotenv_file_which_the_environment_wins_over(tmp_path: Path) -> None:
    write(tmp_path, APP)
    write(tmp_path, "UNCHAINED_API_KEY=file\nUNCHAINED_TIME_ZONE=Europe/Paris\n", ".env")
    assert probe(tmp_path, ASK) == ["file", {}, "Europe/Paris", True]
    assert probe(tmp_path, ASK, UNCHAINED_API_KEY="env")[0] == "env"


def test_a_wrong_value_stops_the_start(tmp_path: Path) -> None:
    write(tmp_path, APP)
    refused = run("python", "-c", "import main", cwd=tmp_path, UNCHAINED_LIMITS="many")
    assert 'field "limits"' in refused.stderr


def test_from_a_module(tmp_path: Path) -> None:
    write(
        tmp_path,
        """
        from unchained.settings import DefaultDjangoSettings, UnchainedSettings

        class Mine(UnchainedSettings):
            api_key: str = "from the module"

        class Django(DefaultDjangoSettings):
            INSTALLED_APPS = ["shop"]
            MIDDLEWARE = ["django.middleware.common.CommonMiddleware", "django.middleware.gzip.GZipMiddleware"]
            STORAGES = {"other": {"BACKEND": "django.core.files.storage.InMemoryStorage"}}
            TIME_ZONE = "Europe/Paris"
            USE_I18N = False
            SOMETHING_NEW = ["kept as it is"]

        DJANGO_LANGUAGE_CODE = "fr"
        ANSWER = 42
        """,
        "config.py",
    )
    write(tmp_path, "", "shop/__init__.py")
    write(tmp_path, "from unchained import Unchained\napp = Unchained(TIME_ZONE='Asia/Tokyo')")
    look = """
        from main import app
        s = app.settings
        result = [
            s.api_key, s.ANSWER, s.LANGUAGE_CODE, s.USE_I18N, s.TIME_ZONE, s.SOMETHING_NEW, sorted(s.STORAGES),
            [s.MIDDLEWARE.count(f"django.middleware.{name}") for name in ("common.CommonMiddleware", "gzip.GZipMiddleware")],
            s.INSTALLED_APPS[0], [name in s.INSTALLED_APPS for name in ("shop", "django.contrib.admin")],
        ]
    """
    expected = [
        "from the module",
        42,
        "fr",
        False,
        "Asia/Tokyo",
        ["kept as it is"],
        ["default", "other", "staticfiles"],
        [1, 1],
        "jazzmin",
        [True, True],
    ]
    assert probe(tmp_path, look, UNCHAINED_SETTINGS_MODULE="config") == expected
    # it can be named in .env too
    write(tmp_path, "UNCHAINED_SETTINGS_MODULE=config\n", ".env")
    assert probe(tmp_path, look) == expected


def test_a_class_that_replaces_the_defaults(tmp_path: Path) -> None:
    write(
        tmp_path,
        """
        from unchained.settings import BaseDjangoSettings

        class Django(BaseDjangoSettings):
            MIDDLEWARE = ["django.middleware.gzip.GZipMiddleware"]
        """,
        "config.py",
    )
    write(tmp_path, "from unchained import Unchained\napp = Unchained()")
    look = "from main import app; result = app.settings.MIDDLEWARE"
    assert probe(tmp_path, look, UNCHAINED_SETTINGS_MODULE="config") == ["django.middleware.gzip.GZipMiddleware"]


STATE = """
    from unchained import BaseState, Unchained

    class State(BaseState):
        count: int = 0

    {}

    @app.get("/")
    async def view(state: State) -> int:
        state.count += 1
        return state.count
    """


def test_the_state_filled_by_the_lifespan(tmp_path: Path) -> None:
    for app in (
        (
            "app = Unchained(state=State())\n    @app.lifespan\n"
            "    async def start(app: Unchained):\n"
            "        app.state.count = 10\n"
            "        yield"
        ),
        "def start():\n        app.state.count = 10\n        yield\n    app = Unchained(state=State(), lifespan=start)",
    ):
        write(tmp_path, STATE.format(app))
        with serving("unchained", "start", "--port", "PORT", "--no-reload", cwd=tmp_path) as client:
            assert [client.get("/api/").json() for _ in range(2)] == [11, 12]


def test_the_state_without_a_lifespan_in_any_thread(tmp_path: Path) -> None:
    write(tmp_path, STATE.format("app = Unchained(state=State())").replace("async def", "def"))
    with serving("unchained", "run", "127.0.0.1:PORT", cwd=tmp_path) as client:
        assert [client.get("/api/").json() for _ in range(2)] == [1, 2]


def test_one_lifespan(tmp_path: Path) -> None:
    write(
        tmp_path,
        """
        from unchained import Unchained
        def start():
            yield
        app = Unchained(lifespan=start)
        app.lifespan(start)
        """,
    )
    assert "already a lifespan" in run("python", "-c", "import main", cwd=tmp_path).stderr
