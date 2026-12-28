from collections.abc import Callable

from django.http import HttpRequest, HttpResponse
from django.utils.decorators import sync_and_async_middleware


@sync_and_async_middleware
def powered_by(get_response: Callable[[HttpRequest], HttpResponse]) -> Callable[[HttpRequest], object]:
    from inspect import iscoroutinefunction

    if iscoroutinefunction(get_response):

        async def amiddleware(request: HttpRequest) -> object:
            response = await get_response(request)
            response["X-Powered-By"] = "unchained"
            return response

        return amiddleware

    def middleware(request: HttpRequest) -> object:
        response = get_response(request)
        response["X-Powered-By"] = "unchained"
        return response

    return middleware
