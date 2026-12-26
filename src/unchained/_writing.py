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
    # as keys, these are "null", "Infinity" and "NaN" in `json`
    return None if b'None":' in content or b'inf":' in content or b'nan":' in content else content
