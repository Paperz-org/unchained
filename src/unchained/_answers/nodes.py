"""
What unchained understands of the schemas that pydantic makes for its core.

pydantic turns each class into a tree of dictionaries, its core schema: `{"type": "nullable", "schema": {...}}`. Some
patches change that tree, to check or write a value with less work. pydantic does not document it, and adds options
in new versions.

So nothing is guessed: `KEYS` has each kind of node that is known here, with all its options. A tree with anything
else raises `Left`, and is left to ninja and pydantic as they are. A new option can make an answer slower, never wrong.
"""

from collections.abc import Callable, Iterator
from typing import Any

from ninja import Schema


class Left(Exception):
    """This is for ninja: something in a schema is not understood here, or does what only ninja's code does."""


_LIMITS = {"le", "ge", "lt", "gt", "strict"}
_LENGTHS = {"min_length", "max_length", "strict"}
_ERROR = {"custom_error_type", "custom_error_message", "custom_error_context"}
_URL = {"max_length", "allowed_schemes", "host_required", "default_host", "default_port", "default_path"}
_URL |= {"preserve_empty_path", "strict", "cls"}
_FIELD = {"schema", "validation_alias", "serialization_alias", "serialization_exclude", "serialization_exclude_if"}
_CALLED = {"function", "schema", "json_schema_input_schema"}

#: By kind of node, the options that are understood, besides those that any node has
KEYS: dict[str, set[str]] = {
    "any": set(),
    "none": set(),
    "bool": {"strict"},
    "int": {*_LIMITS, "multiple_of"},
    "float": {*_LIMITS, "multiple_of", "allow_inf_nan"},
    "decimal": {*_LIMITS, "multiple_of", "allow_inf_nan", "max_digits", "decimal_places"},
    "str": {
        *_LENGTHS,
        *("pattern", "strip_whitespace", "to_lower", "to_upper", "regex_engine", "coerce_numbers_to_str"),
        "ascii_only",
    },
    "bytes": _LENGTHS,
    "date": {*_LIMITS, "now_op", "now_utc_offset"},
    "time": {*_LIMITS, "tz_constraint", "microseconds_precision"},
    "datetime": {*_LIMITS, "now_op", "now_utc_offset", "tz_constraint", "microseconds_precision"},
    "timedelta": {*_LIMITS, "microseconds_precision", "multiple_of"},
    "uuid": {"version", "strict"},
    "literal": {"expected"},
    "enum": {"cls", "members", "sub_type", "missing", "strict"},
    "url": _URL,
    "multi-host-url": _URL,
    "is-instance": {"cls", "cls_repr"},
    "nullable": {"schema", "strict"},
    "default": {
        *("schema", "default", "default_factory", "default_factory_takes_data", "on_error", "validate_default"),
        *("copy_default", "strict"),
    },
    "list": {*_LENGTHS, "items_schema", "fail_fast"},
    "set": {*_LENGTHS, "items_schema", "fail_fast"},
    "frozenset": {*_LENGTHS, "items_schema", "fail_fast"},
    "tuple": {*_LENGTHS, "items_schema", "variadic_item_index", "fail_fast"},
    "dict": {*_LENGTHS, "keys_schema", "values_schema", "fail_fast"},
    "union": {*_ERROR, "choices", "auto_collapse", "mode", "strict"},
    "tagged-union": {*_ERROR, "choices", "discriminator", "strict", "from_attributes"},
    "chain": {"steps"},
    "lax-or-strict": {"lax_schema", "strict_schema", "strict"},
    "json-or-python": {"json_schema", "python_schema"},
    "function-before": _CALLED,
    "function-after": _CALLED,
    "function-wrap": _CALLED,
    "function-plain": _CALLED,
    "model": {
        *("cls", "schema", "config", "custom_init", "post_init", "root_model", "strict", "frozen"),
        *("generic_origin", "revalidate_instances", "extra_behavior"),
    },
    "model-fields": {
        *("fields", "model_name", "computed_fields", "strict", "from_attributes", "extra_behavior"),
        *("extras_schema", "extras_keys_schema"),
    },
    "model-field": {*_FIELD, "frozen"},
    "dataclass": {
        *("cls", "cls_name", "schema", "config", "fields", "post_init", "slots", "frozen", "strict"),
        *("generic_origin", "revalidate_instances"),
    },
    "dataclass-args": {"dataclass_name", "fields", "computed_fields", "collect_init_only", "extra_behavior"},
    "dataclass-field": {*_FIELD, "name", "init", "init_only", "kw_only", "frozen"},
    "typed-dict": {
        *("fields", "cls", "cls_name", "config", "computed_fields", "strict", "total", "extra_behavior"),
        "extras_schema",
    },
    "typed-dict-field": {*_FIELD, "required"},
    "definitions": {"schema", "definitions"},
    "definition-ref": {"schema_ref"},
}
_OF_ANY = {"type", "ref", "metadata"}
#: The options of the function of a validator
_OF_FUNCTIONS = {"type", "function", "field_name"}
#: The options of a class, `model_config` for the core
_OF_CONFIG = {
    *("title", "from_attributes", "extra_fields_behavior", "strict", "revalidate_instances", "validate_default"),
    *("validate_by_alias", "validate_by_name", "serialize_by_alias", "loc_by_alias", "hide_input_in_errors"),
    *("str_max_length", "str_min_length", "str_strip_whitespace", "str_to_lower", "str_to_upper", "regex_engine"),
    *("allow_inf_nan", "coerce_numbers_to_str", "cache_strings", "url_preserve_empty_path", "val_json_bytes"),
    *("ser_json_timedelta", "ser_json_temporal", "ser_json_bytes", "ser_json_inf_nan", "polymorphic_serialization"),
    *("typed_dict_total", "validation_error_cause"),
}
#: The options that hold other nodes: one, a list, or a dictionary of them
_INSIDE = {
    *("schema", "items_schema", "keys_schema", "values_schema", "extras_schema", "extras_keys_schema", "steps"),
    *("lax_schema", "strict_schema", "json_schema", "python_schema", "choices", "definitions", "fields"),
}


def method_of(kind: Any, name: str) -> Any:
    """The function behind a method of a library, or what is equal to nothing when a version has it no more."""
    return getattr(vars(kind).get(name), "__func__", None) or object()


_ninja: Any = method_of(Schema, "_run_root_validator")


def understood(node: Any, *more: str) -> None:
    """Raises `Left` unless all that a node says is known here; `more` has the options that its caller knows too."""
    known = KEYS.get(node["type"])
    if (
        known is None
        or not node.keys() <= known | _OF_ANY | {*more}
        or not (node.get("config") or {}).keys() <= _OF_CONFIG
        or ("function" in node and not node["function"].keys() <= _OF_FUNCTIONS)
    ):
        raise Left


def _each(held: Any, change: Callable[[Any], Any]) -> Any:
    if isinstance(held, dict):
        return change(held) if type(held.get("type")) is str else {key: _each(one, change) for key, one in held.items()}
    if isinstance(held, list | tuple):
        return type(held)(_each(one, change) for one in held)
    return held  # the label of a choice


def rebuilt(node: Any, change: Callable[[Any], Any], *more: str) -> Any:
    """The same node, once it is understood, with each of those inside changed."""
    understood(node, *more)
    return {key: _each(value, change) if key in _INSIDE else value for key, value in node.items()}


def every(node: Any) -> Iterator[Any]:
    """A node and all those inside, understood or not."""
    inside: list[Any] = []
    for key in _INSIDE & node.keys():
        _each(node[key], inside.append)
    yield node
    for one in inside:
        yield from every(one)


def is_ninja(node: Any) -> bool:
    """Whether a node is the code that ninja puts around each of its schemas."""
    return node["type"] == "function-wrap" and getattr(node["function"]["function"], "__func__", None) is _ninja


def key_of(core: Any, name: str) -> str:
    """What a field of a schema is read from: an attribute of an object, or a key."""
    found = core["schema"]["fields"][name].get("validation_alias", name)
    if core.get("config", {}).get("validate_by_alias") is False:
        return name
    if type(found) is not str:
        raise Left
    return found


def is_simple(schema: Any) -> bool:
    """Whether ninja's code gives pydantic what is in the object, and nothing else."""
    if schema._ninja_resolvers or schema.model_config.get("extra") or schema.model_config.get("validate_assignment"):
        return False
    validators = schema.__pydantic_decorators__.model_validators
    # one that runs before may count on what ninja gives
    if any(one.info.mode != "after" for name, one in validators.items() if name != "_run_root_validator"):
        return False
    return all(isinstance(field.validation_alias, str | None) for field in schema.model_fields.values())


def opened(core: Any) -> tuple[Any, dict[str, Any]]:
    """The schema itself, and by name those that it uses several times."""
    if core["type"] != "definitions":
        return core, {}
    understood(core)
    return core["schema"], {one["ref"]: one for one in core["definitions"]}


def closed(core: Any, definitions: list[Any]) -> Any:
    return {"type": "definitions", "schema": core, "definitions": definitions} if definitions else core
