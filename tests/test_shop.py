"""The example, as one file and once converted: the same requests get the same answers."""

import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.servers import UNCHAINED, ok, serving

SHOP = Path(__file__).parent.parent / "examples" / "shop"


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    return Path(shutil.copytree(SHOP, tmp_path / "shop", ignore=shutil.ignore_patterns("__pycache__")))


def visit(client: httpx.Client) -> list[Any]:
    """Every feature of the example."""
    ann, bob = {"X-Token": "a"}, {"X-Token": "b"}
    requests: list[tuple[str, str, dict[str, Any]]] = [
        ("POST", "/api/customers", {"json": {"name": "ann", "token": "a"}}),
        ("POST", "/api/customers", {"json": {"name": "bob", "token": "b"}}),
        ("POST", "/api/customers", {"json": {"name": "no token"}}),
        ("GET", "/api/customers?search=an&limit=5", {}),
        ("GET", "/api/me", {"headers": ann}),
        ("GET", "/api/me", {"headers": {"X-Token": "?"}}),
        ("GET", "/api/me", {}),
        ("POST", "/api/me/products/", {"json": {"name": "tea", "price": "2.50", "seller_id": 1}, "headers": ann}),
        ("POST", "/api/me/products/", {"json": {"name": "tea", "price": "2.50", "seller_id": 9}, "headers": ann}),
        ("GET", "/api/me/products/", {"headers": ann}),
        ("GET", "/api/me/products/", {"headers": bob}),
        ("PATCH", "/api/me/products/1", {"json": {"price": "3"}, "headers": bob}),
        ("PATCH", "/api/me/products/1", {"json": {"price": "3"}, "headers": ann}),
        ("GET", "/api/products/", {}),
        ("GET", "/api/prices/1?double=1", {}),
        ("GET", "/api/prices/9", {}),
        ("POST", "/api/reviews/", {"json": {"text": "good", "stars": 5}}),
        ("POST", "/api/reviews/", {"json": {"text": "too good", "stars": 6}}),
        ("GET", "/api/reviews/", {}),
        ("GET", "/", {}),
        ("GET", "/api/docs", {}),
        ("GET", "/api/openapi.json", {}),
        ("GET", "/admin/login/", {}),
    ]
    answers = []
    for method, url, options in requests:
        answer = client.request(method, url, **options)
        json = "json" in answer.headers["content-type"]
        content = answer.json() if json else "<h1>" in answer.text or answer.status_code
        answers.append((method, url, answer.status_code, answer.headers["x-powered-by"], content))
    return answers


EXPECTED = [201, 201, 422, 200, 200, 401, 422, 201, 422, 200, 200, 404, 200, 200, 200, 404]
EXPECTED += [201, 422, 200, 200, 200, 200, 200]


def visit_one_file(shop: Path) -> list[Any]:
    ok(UNCHAINED, "manage", "migrate", cwd=shop)
    with serving(UNCHAINED, "serve", "127.0.0.1:PORT", cwd=shop) as client:
        return visit(client)


def visit_converted(shop: Path, project: Path) -> list[Any]:
    output = ok(UNCHAINED, "convert", str(project), "--name", "site_", cwd=shop)
    assert "Not converted" not in output
    assert not (project / "site_" / "main" / "unused.py").exists()
    # nothing of nanodjango is left
    assert not [path for path in project.rglob("*.py") if "nanodjango" in path.read_text()]

    # like `unchained serve`; a new project is in debug mode
    settings = project / "site_" / "settings.py"
    settings.write_text(settings.read_text() + 'DEBUG = False\nALLOWED_HOSTS = ["*"]\n')
    ok("python", "manage.py", "makemigrations", "--check", cwd=project)
    ok("python", "manage.py", "migrate", cwd=project)
    with serving("uvicorn", "site_.asgi:application", "--port", "PORT", cwd=project) as client:
        return visit(client)


def test_one_file_and_project_answer_the_same(shop: Path, tmp_path: Path) -> None:
    ok(UNCHAINED, "manage", "makemigrations", "main", cwd=shop)
    with ThreadPoolExecutor(2) as together:
        first = together.submit(visit_one_file, shop)
        second = together.submit(visit_converted, shop, tmp_path / "project")
        one_file, converted = first.result(), second.result()

    assert [status for _, _, status, _, _ in one_file] == EXPECTED, one_file
    assert one_file[14][-1] == {"price": "6.00 EUR"}
    assert one_file[21][-1]["info"]["title"] == "Shop"

    def comparable(answers: list[Any]) -> list[Any]:
        # ninja names operations after the module of the view
        def plain(content: Any) -> Any:
            if isinstance(content, dict):
                return {key: plain(value) for key, value in content.items() if key != "operationId"}
            return [plain(value) for value in content] if isinstance(content, list) else content

        return [(*answer[:-1], plain(answer[-1])) for answer in answers]

    assert comparable(converted) == comparable(one_file)


def test_the_development_server(shop: Path) -> None:
    ok("python", "-c", "import main", cwd=shop)
    with serving(UNCHAINED, "run", "127.0.0.1:PORT", cwd=shop) as client:
        assert [status for _, _, status, _, _ in visit(client)] == EXPECTED
