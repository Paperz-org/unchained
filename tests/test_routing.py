from dataclasses import dataclass
from typing import Annotated, Any

import pytest
from django.http import HttpRequest, HttpResponse
from django.utils.translation import override
from ninja.errors import ConfigError
from ninja.openapi.schema import OpenAPISchema
from pydantic import PydanticSchemaGenerationError

from tests.shelf.models import Author
from unchained import API, Depends, Router, Schema, context, routing
from unchained.testing import TestClient


class Out(Schema):
    id: int


def responses(api: API, path: str = "/", method: str = "get") -> dict[int, Any]:
    found = api.get_openapi_schema(path_prefix="")["paths"][path][method]["responses"]
    return {
        status: response.get("content", {}).get("application/json", {}).get("schema")
        for status, response in found.items()
    }


def test_the_return_annotation_is_the_response() -> None:
    api = API()

    @api.get("/")
    def view() -> Out:
        return {"id": "3", "password": "x"}  # type: ignore[return-value]

    assert TestClient(api).get("/").json() == {"id": 3}
    assert responses(api) == {200: {"$ref": "#/components/schemas/Out"}}


def test_response_wins_over_the_annotation() -> None:
    api = API()

    @api.get("/", response=Out)
    def view() -> Author:
        return Author(id=1, name="x")

    assert TestClient(api).get("/").json() == {"id": 1}


def test_a_model_is_not_a_response_by_itself() -> None:
    "it would show every column; the error comes at startup"
    with pytest.raises(PydanticSchemaGenerationError):

        @API().get("/")
        def view() -> Author:
            return Author()


@pytest.mark.parametrize("returned", [HttpResponse, Any])
def test_annotations_that_say_nothing_of_the_content(returned: Any) -> None:
    def view() -> Any:
        return HttpResponse("raw")

    view.__annotations__["return"] = returned
    api = API()
    api.get("/")(view)
    assert TestClient(api).get("/").content == b"raw"


def test_status_code() -> None:
    api = API()

    @api.post("/typed", status_code=201)
    def typed() -> Out:
        return Out(id=1)

    @api.post("/untyped", status_code=202)
    def untyped() -> Any:
        return {"a": 1}

    client = TestClient(api)
    assert (client.post("/typed").status_code, client.post("/typed").json()) == (201, {"id": 1})
    assert (client.post("/untyped").status_code, client.post("/untyped").json()) == (202, {"a": 1})
    assert [*responses(api, "/typed", "post")] == [201]


def test_every_method_on_apis_and_routers() -> None:
    api, router, nested = API(), Router(), Router()
    for routes in (api, router, nested):
        for method in ("get", "post", "put", "patch", "delete"):

            def view(name: Annotated[str, Depends(lambda method=Depends(lambda: "x"): method)]) -> str:
                return name

            getattr(routes, method)("/it")(view)
    router.include_router(nested, "/nested")
    api.include_router(router, "/router")

    client = TestClient(api)
    for path in ("/it", "/router/it", "/router/nested/it"):
        for method in ("get", "post", "put", "patch", "delete"):
            assert getattr(client, method)(path).json() == "x"


def test_dataclasses_are_answers() -> None:
    @dataclass
    class Point:
        x: int
        next: "Point | None" = None

    api = API()

    @api.get("/")
    def view():  # type: ignore[no-untyped-def]
        return {"points": [Point(1, Point(2))]}

    assert TestClient(api).get("/").json() == {"points": [{"x": 1, "next": {"x": 2, "next": None}}]}


def test_the_errors_and_responses_modules() -> None:
    from unchained import HttpError, ValidationError, errors, responses

    assert (errors.HTTPError, errors.ValidationError) == (HttpError, ValidationError)
    assert responses.HTTPResponse is HttpResponse


def test_a_response_that_cannot_be_copied(monkeypatch: pytest.MonkeyPatch) -> None:
    """A later version of Django may keep something else in it."""
    copied = API().create_temporal_response(HttpRequest())
    monkeypatch.setattr(routing, "_empty", lambda content_type: None)
    made = API().create_temporal_response(HttpRequest())
    assert (made.content, dict(made.headers)) == (copied.content, dict(copied.headers))


def test_no_app_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(context, "_apps", [])
    with pytest.raises(ConfigError, match="create one with Unchained"):
        context.get_app(HttpRequest())


def test_the_description_is_made_once(monkeypatch: pytest.MonkeyPatch) -> None:
    api = API()
    made: list[str] = []
    init = OpenAPISchema.__init__

    def seen(self: OpenAPISchema, api: Any, path_prefix: str) -> None:
        made.append(path_prefix)
        init(self, api, path_prefix)

    monkeypatch.setattr(OpenAPISchema, "__init__", seen)

    @api.get("/one")
    def one() -> int:
        return 1

    first = api.get_openapi_schema(path_prefix="")
    first["paths"]["/one"]["get"]["summary"] = "changed by the one who asked"
    second = api.get_openapi_schema(path_prefix="")
    assert second["paths"]["/one"]["get"]["summary"] == "One"
    assert (type(second), second.api, made) == (OpenAPISchema, api, [""])

    assert "/v2/one" in api.get_openapi_schema(path_prefix="v2")["paths"]
    with override("fr"):
        api.get_openapi_schema(path_prefix="")
    assert made == ["", "v2", ""]

    with pytest.raises(ConfigError, match="frozen"):  # by ninja: what is described does not change
        api.get("/two")(one)
    for tenant in range(100):  # a prefix may come from the address
        api.get_openapi_schema(path_prefix=f"{tenant}")
    assert len(api._described) < 20
