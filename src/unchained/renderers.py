"""How answers are written: `Unchained(renderer=MsgspecRenderer())`. Needs `unchained[msgspec]`."""

from typing import Any

import msgspec
from django.http import HttpRequest
from ninja.renderers import JSONRenderer

from .routing import Encoder

_encode = msgspec.json.Encoder(enc_hook=Encoder().default).encode


class MsgspecRenderer(JSONRenderer):
    """JSON written by msgspec: dates keep their microseconds, and an infinite number is a null."""

    def render(self, request: HttpRequest, data: Any, *, response_status: int) -> Any:
        return _encode(data)


#: pydantic may write by itself what it writes alike
_render: Any = MsgspecRenderer.render
_render.direct = True
