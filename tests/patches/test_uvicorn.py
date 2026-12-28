"""The access log: the same lines as uvicorn's."""

import logging
from typing import Any

import pytest
from uvicorn.logging import AccessFormatter

from unchained._patches import uvicorn as patch

USUAL = '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s'
FORMATS: list[tuple[str, Any]] = [
    (USUAL, "%"),
    ("%(asctime)s %(name)s %(message)s %(status_code)s %(levelname)s", "%"),
    ("{levelprefix} {client_addr} {request_line} {status_code} {process}", "{"),
    ("$levelprefix $request_line", "$"),
]


class Own(AccessFormatter):
    def get_status_code(self, status_code: int) -> str:
        return f"<{status_code}>"


def record(status: Any = 200, level: int = logging.INFO, **extra: Any) -> logging.LogRecord:
    args = ("1.2.3.4:5", "GET", "/a?b=%20é", "1.1", status)
    made = logging.LogRecord("uvicorn.access", level, "x.py", 1, '%s - "%s %s HTTP/%s" %d', args, None)
    vars(made).update(extra)
    return made


@pytest.mark.parametrize("colors", [True, False])
@pytest.mark.parametrize("kind", [AccessFormatter, Own])
@pytest.mark.parametrize("form", FORMATS)
def test_the_same_lines(monkeypatch: pytest.MonkeyPatch, form: tuple[str, Any], kind: Any, colors: bool) -> None:
    formatter = kind(form[0], style=form[1], use_colors=colors)
    records = [record(status) for status in (100, 200, 204, 302, 404, 500, 299, 700)]
    records += [record(level=level) for level in (5, 10, 30, 40, 50, 25)]
    records += [record(color_message="%s %s %s %s %d")]
    for one in records:
        before = {**vars(one)}
        monkeypatch.setattr(AccessFormatter, "formatMessage", patch._format)
        ours = formatter.format(one)
        assert {**vars(one), "message": 0, "asctime": 0} == {**before, "message": 0, "asctime": 0}
        monkeypatch.setattr(AccessFormatter, "formatMessage", patch._uvicorn)
        assert ours == formatter.format(one)
