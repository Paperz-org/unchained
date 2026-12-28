"""The access log: the same lines as uvicorn's."""

import logging
from typing import Any

import pytest
from uvicorn.logging import AccessFormatter, ColourizedFormatter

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


def green(text: Any) -> str:
    return f"<{text}>"


class Colored(AccessFormatter):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.level_name_colors = {logging.INFO: green}
        self.status_code_colours = {2: green}


class Below(AccessFormatter):
    def formatMessage(self, record: logging.LogRecord) -> str:
        before = {**vars(record)}
        line = super().formatMessage(record)
        assert vars(record) == before
        return f"{line} {record.args}"


class Record(logging.LogRecord):
    @property
    def seen(self) -> str:
        return f"seen {self.levelname}"


class Reads(ColourizedFormatter):
    def formatMessage(self, record: Any) -> str:
        return str(record.seen)


class Seen(AccessFormatter, Reads):
    """uvicorn's method calls the next one, which is not uvicorn's here."""


def test_colors_and_classes_of_ones_own(monkeypatch: pytest.MonkeyPatch) -> None:
    def both(formatter: AccessFormatter, one: logging.LogRecord) -> str:
        found = []
        for how in (patch._format, patch._uvicorn):
            monkeypatch.setattr(AccessFormatter, "formatMessage", how)
            found.append(formatter.formatMessage(one))
        assert found[0] == found[1]
        return found[0]

    usual = AccessFormatter(USUAL, use_colors=True)
    assert "<" not in both(usual, record())
    monkeypatch.setitem(AccessFormatter.status_code_colours, 2, green)  # once a line was written
    assert "<200 OK>" in both(usual, record())
    assert "<INFO>" in both(Colored(USUAL, use_colors=True), record())
    assert "'/a?b=" in both(Below(USUAL, use_colors=False), record())
    own = Record("uvicorn.access", logging.INFO, "x.py", 1, "", record().args, None)
    assert both(Seen(USUAL, use_colors=False), own) == "seen INFO"
