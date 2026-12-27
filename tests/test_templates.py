"""Templates are read and compiled once, but for those that are being written."""

from pathlib import Path

import pytest

from tests.servers import probe, write

APP = """
    from django.shortcuts import render
    from unchained import Unchained

    app = Unchained({options})
    app.templates = {{"in_code.html": "code"}}

    @app.route("/page")
    def page(request):
        return render(request, "page.html")

    @app.route("/code")
    def code(request):
        return render(request, "in_code.html")
    """
ASK = """
    from pathlib import Path
    from django.conf import settings
    from main import app
    from django.test import Client
    {before}
    ask = lambda path: Client().get(path).content.decode()
    result = [ask("/page"), ask("/code")]
    Path("templates/page.html").write_text("after")
    result.append(ask("/page"))
    """


@pytest.mark.parametrize(
    ("options", "before", "last"),
    [
        ("DEBUG=False", "", "before"),
        ("", "settings.DEBUG = False", "before"),  # as `serve` does, once the app is made
        ("DEBUG=True", "", "after"),
        ("DEBUG=False, TEMPLATES=lambda default: default", "", "before"),
        # one that is given whole is as it is written
        (
            """DEBUG=False, TEMPLATES=[{
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "OPTIONS": {"loaders": [
            ("django.template.loaders.filesystem.Loader", ["templates"]),
            ("django.template.loaders.locmem.Loader", {"in_code.html": "code"}),
        ]},
    }]""",
            "",
            "after",
        ),
    ],
)
def test_a_template_that_changes(tmp_path: Path, options: str, before: str, last: str) -> None:
    write(tmp_path, APP.format(options=options))
    (tmp_path / "templates").mkdir()
    (tmp_path / "static-collected").mkdir()  # whitenoise warns when it is not there
    (tmp_path / "templates" / "page.html").write_text("before")
    assert probe(tmp_path, ASK.format(before=before)) == ["before", "code", last]


def test_a_server_does_not_load_the_tests_of_django(tmp_path: Path) -> None:
    write(tmp_path, "from unchained import Unchained\napp = Unchained()")
    ask = """
        import sys
        from main import app
        result = [name for name in sys.modules if name.split(".")[:2] == ["django", "test"]]
        import django.test
        from django.core.signals import setting_changed
        from django.test.signals import setting_changed as same
        from ninja import conf
        result += [setting_changed is same, django.test.Client.__name__]
        result.append(any(conf.reload_ninja_settings is one[1]() for one in setting_changed.receivers))
        """
    assert probe(tmp_path, ask) == [True, "Client", True]
