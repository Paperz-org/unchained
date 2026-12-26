"""The example, in development and in production."""

import shutil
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


def check(answers: list[Any]) -> None:
    assert [status for _, _, status, _, _ in answers] == EXPECTED, answers
    assert answers[14][-1] == {"price": "6.00 EUR"}
    assert answers[21][-1]["info"]["title"] == "Shop"


def test_production(shop: Path) -> None:
    ok(UNCHAINED, "migrations", "create", cwd=shop)
    ok(UNCHAINED, "migrations", "apply", cwd=shop)
    with serving(UNCHAINED, "serve", "127.0.0.1:PORT", cwd=shop) as client:
        check(visit(client))


def test_development(shop: Path) -> None:
    ok("python", "-c", "import main", cwd=shop)
    with serving(UNCHAINED, "run", "127.0.0.1:PORT", cwd=shop) as client:
        check(visit(client))
