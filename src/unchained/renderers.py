"""How answers are written: `Unchained(renderer=MsgspecRenderer())`. Needs `unchained[msgspec]`."""

from typing import Any

import msgspec
from django.http import HttpRequest
from ninja.renderers import JSONRenderer

from .routing import OURS, Encoder, plain

_encode = msgspec.json.Encoder(enc_hook=plain).encode


class MsgspecRenderer(JSONRenderer):
    """
    JSON written by msgspec, for structs and for values without a schema: `dict`, `Any`, or nothing declared.

    What msgspec does not know is first made plain by pydantic, as the usual renderer does: schemas, dataclasses,
    translations, subclasses of `str` or `int`... Only `None` and booleans cannot be the keys of a dictionary.

    An answer declared with a schema is written by pydantic in any case, for its serializers are made for it.
    """

    encoder_class = Encoder

    def render(self, request: HttpRequest, data: Any, *, response_status: int) -> Any:
        return _encode(data)


OURS.add(MsgspecRenderer.render)
