"""JSON of ordinary data, written by pydantic: `json` takes longer."""

import marshal
from typing import Any

from pydantic_core import PydanticSerializationError, to_json


def ordinary(data: Any) -> bytes | None:
    """
    What `json` writes, or None when some of the data is not ordinary.

    `marshal` is what tells it the fastest: it refuses dates, decimals, objects and subclasses.
    """
    try:
        marshal.dumps(data)
        content = to_json(data)
    except (ValueError, PydanticSerializationError):
        return None
    return content if are_keys_alike(content) else None


def are_keys_alike(content: bytes) -> bool:
    """Whether no key may be one of those that are "null", "Infinity" and "NaN" in `json`."""
    return not (b'None":' in content or b'inf":' in content or b'nan":' in content)
