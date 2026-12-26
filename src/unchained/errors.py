"""What to raise for an error response."""

from ninja.errors import HttpError, ValidationError

HTTPError = HttpError

__all__ = ["HTTPError", "HttpError", "ValidationError"]
