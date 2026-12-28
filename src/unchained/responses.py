"""The response, for the views that build their own."""

from django.http import HttpResponse

HTTPResponse = HttpResponse

__all__ = ["HTTPResponse", "HttpResponse"]
