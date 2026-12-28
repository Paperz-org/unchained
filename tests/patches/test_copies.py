"""
The functions of the libraries that unchained copies, or whose inside it relies on: which text of them was read.

When one fails, a new version changed that function. Compare it with ours again, take what is new, such as a security
fix, then add its digest here.
"""

import ast
from hashlib import sha256
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path

import pytest

#: Each with the module of ours that follows it, and the digests that were compared with it.
READ = {
    "django.core.handlers.asgi:ASGIHandler.__call__": ("django/handler.py", {"f252eb4e"}),
    "django.core.handlers.asgi:ASGIHandler.handle": ("django/handler.py", {"2e2dae70", "f9fc95b6"}),  # 5.2 and 6.0, 6.1
    "django.core.handlers.asgi:ASGIHandler.read_body": ("django/handler.py", {"2c9cdd95", "1205cc8f"}),  # 5.2, 6.0
    "django.core.handlers.base:BaseHandler.load_middleware": ("django/handler.py", {"afd9de86", "23f663f8"}),
    "django.http.response:HttpResponseBase.close": ("django/handler.py", {"904ada76"}),
    "django.db:close_old_connections": ("asgiref.py", {"f5cf044c"}),
    "django.core.handlers.exception:convert_exception_to_response": ("django/middleware.py", {"eadf7045"}),
    "django.utils.deprecation:MiddlewareMixin.__acall__": ("django/middleware.py", {"1e8071ad"}),
    "django.contrib.auth.hashers:acheck_password": ("django/passwords.py", {"dcc53a0d", "da2f663f"}),
    "django.contrib.auth.base_user:AbstractBaseUser.set_password": ("django/passwords.py", {"d2759ea8"}),
    "django.contrib.auth.base_user:AbstractBaseUser.acheck_password": ("django/passwords.py", {"6fab2944"}),
    "django.contrib.auth.backends:ModelBackend.aauthenticate": ("django/passwords.py", {"edde5fcd", "7ab73f82"}),
    "django.contrib.auth.backends:ModelBackend.get_user": ("ninja/auth.py", {"a40f890d"}),
    "django.contrib.auth.models:UserManager._acreate_user": ("django/passwords.py", {"a59380c9"}),
    "django.contrib.auth.models:UserManager._create_user_object": ("django/passwords.py", {"42170391"}),
    "django.contrib.auth:get_user": ("ninja/auth.py", {"32127fae"}),
    "asgiref.local:_CVar.__getattr__": ("asgiref.py", {"4f14a8cc"}),
    "asgiref.local:_CVar._storage": ("asgiref.py", {"6e6d3c52"}),
    "asgiref.sync:ThreadSensitiveContext.__aexit__": ("asgiref.py", {"907dddff"}),
    "asgiref.sync:SyncToAsync.__call__": ("asgiref.py", {"715136d1"}),
    "ninja.operation:AsyncOperation._run_authentication": ("ninja/auth.py", {"cdc15564"}),
}
#: From Django 6.1
RECENT = {
    "django.contrib.auth:acheck_password_with_timing_attack_mitigation": ("django/passwords.py", {"d244afdb"}),
}


def digest(name: str) -> str | None:
    """That of the text in the file: the function in memory may be ours."""
    module, _, path = name.partition(":")
    found = find_spec(module)
    assert found and found.origin
    source = Path(found.origin).read_text()
    node: ast.AST | None = ast.parse(source)
    for part in path.split("."):
        node = next((one for one in getattr(node, "body", []) if getattr(one, "name", None) == part), None)
    return sha256((ast.get_source_segment(source, node) or "").encode()).hexdigest()[:8] if node else None


@pytest.mark.parametrize("name", [*READ, *RECENT])
def test_the_original_is_the_one_that_was_read(name: str) -> None:
    ours, known = {**READ, **RECENT}[name]
    found = digest(name)
    if found is None and name in RECENT:
        pytest.skip("not in this version")
    package = {"asgiref": "asgiref", "ninja": "django-ninja"}.get(name.partition(".")[0], "django")
    assert found in known, (
        f"{name} is another one in {package} {version(package)}. Compare it with what replaces it in "
        f"unchained/_patches/{ours}, then add {found!r} to READ, in {Path(__file__).name}."
    )
