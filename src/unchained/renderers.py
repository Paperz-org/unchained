"""How answers are written: `Unchained(renderer=MsgspecRenderer())`. Needs `unchained[msgspec]`."""

from typing import Any

import msgspec
from django.http import HttpRequest
from ninja.renderers import JSONRenderer

from .routing import Encoder

_encode = msgspec.json.Encoder(enc_hook=Encoder().default).encode


class MsgspecRenderer(JSONRenderer):
    """JSON written by msgspec, whether an answer has a schema or not."""

    encoder_class = Encoder

    def render(self, request: HttpRequest, data: Any, *, response_status: int) -> Any:
        return _encode(data)


#: given to it at once, see `_patches/ninja/output.py`
_render: Any = MsgspecRenderer.render
_render.is_known = True
