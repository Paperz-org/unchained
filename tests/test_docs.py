"""Every example of the documentation runs, and `curl` answers what it says."""

import json
import re
import shlex
from pathlib import Path

import pytest

from tests.servers import UNCHAINED, ok, serving

ROOT = Path(__file__).parent.parent
BLOCK = re.compile(r"^```(\w+)(?: title=\"([^\"]+)\")?\n(.*?)^```", re.MULTILINE | re.DOTALL)
#: one example: files, then commands and their answers
PAGES = {
    f"{page.stem}-{number}": example
    for page in [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
    for number, example in enumerate(re.split(r"^## ", page.read_text(), flags=re.MULTILINE))
    if "$ curl" in example
}


@pytest.mark.parametrize("example", PAGES.values(), ids=PAGES.keys())
def test_example(example: str, tmp_path: Path) -> None:
    blocks = BLOCK.findall(example)
    for language, title, source in blocks:
        if language == "python":
            path = tmp_path / (title or "main.py")
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(source)
            if path.parent != tmp_path:
                (path.parent / "__init__.py").touch()

    # by any tool, not only our command
    ok("python", "-c", "import main", cwd=tmp_path)
    with serving(UNCHAINED, "run", "127.0.0.1:PORT", cwd=tmp_path) as client:
        for language, _, session in blocks:
            for command, answer in re.findall(r"^\$ (curl .*)\n((?:[^$\n].*\n)*)", session, re.MULTILINE):
                assert language == "console"
                method, headers, body, url = "GET", {}, None, ""
                words = iter(shlex.split(command)[1:])
                for word in words:
                    if word == "-X":
                        method = next(words)
                    elif word == "-H":
                        name, value = next(words).split(": ")
                        headers[name] = value
                    elif word == "--json":
                        method, body = "POST" if method == "GET" else method, json.loads(next(words))
                    else:
                        url = word.removeprefix("localhost:8000")
                given = client.request(method, url, headers=headers, json=body)
                expected = json.loads(answer) if answer else ""
                assert (given.json() if given.content else "") == expected, command
