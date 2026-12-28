"""ninja's authentication: `API(auth=...)`, `@app.get(..., auth=...)`."""

from ._settings import lent

with lent():
    from ninja.security import (
        APIKeyCookie,
        APIKeyHeader,
        APIKeyQuery,
        HttpBasicAuth,
        HttpBearer,
        SessionAuth,
        SessionAuthSuperUser,
        django_auth,
        django_auth_is_staff,
        django_auth_superuser,
    )

__all__ = [
    "APIKeyCookie",
    "APIKeyHeader",
    "APIKeyQuery",
    "HttpBasicAuth",
    "HttpBearer",
    "SessionAuth",
    "SessionAuthSuperUser",
    "django_auth",
    "django_auth_is_staff",
    "django_auth_superuser",
]
