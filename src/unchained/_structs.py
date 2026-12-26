"""
`msgspec.Struct` where a schema is expected: in the body of a request, and in an answer.

pydantic is told how to check one, so ninja does with it all it does with a schema: errors,
documentation, pages. When there is nothing else in the body or the answer, msgspec goes from
the bytes to the objects, and back, by itself.

msgspec is imported once a view uses it: without a struct, nothing here runs.
"""

import re
import sys
from functools import cache, reduce
from inspect import getattr_static
from operator import or_
from types import UnionType
from typing import TYPE_CHECKING, Annotated, Any, Union, cast, get_args, get_origin

from django.db.models import Manager, Model, QuerySet
from django.db.models.fields.related_descriptors import (
    ForwardManyToOneDescriptor,
    ForwardOneToOneDescriptor,
    ManyToManyDescriptor,
    ReverseManyToOneDescriptor,
    ReverseOneToOneDescriptor,
)
from ninja.errors import ConfigError
from ninja.params.models import Body, Param
from ninja.parser import Parser
from ninja.streaming import _StreamAlias
from pydantic import ValidationError
from pydantic_core import PydanticCustomError, core_schema

from ._patches.django.models import is_column
from ._patches.django.prefetch import list_of

if TYPE_CHECKING:
    from inspect import Parameter

    import msgspec

_STEP = re.compile(r"\.(\w+)|\[(\d+)\]|\[(\.\.\.)\]")


def is_struct(annotation: Any) -> bool:
    known: Any = sys.modules.get("msgspec")
    return known is not None and isinstance(annotation, type) and issubclass(annotation, known.Struct)


def _has_struct(annotation: Any) -> bool:
    return is_struct(annotation) or any(map(_has_struct, get_args(annotation)))


# in the eyes of pydantic


class _Open:
    """An object as msgspec can read it: with lists for its related objects."""

    def __init__(self, value: Any) -> None:
        self._value = value

    def __getattr__(self, name: str) -> Any:
        return _opened(getattr(self._value, name))


def _opened(value: Any) -> Any:
    if isinstance(value, Manager):
        value = value.all()
    if isinstance(value, QuerySet | list | tuple):
        return [_opened(one) for one in value]
    return _Open(value) if isinstance(value, Model) else value


def _error(error: Exception, value: Any) -> ValidationError:
    """msgspec stops at the first error, and tells where in its text."""
    text, _, path = str(error).partition(" - at `")
    where = [int(index) if index else name or more for name, index, more in _STEP.findall(path)]
    kind = PydanticCustomError("struct", cast(Any, text))
    return ValidationError.from_exception_data("struct", [{"type": kind, "loc": tuple(where), "input": value}])


class Struct:
    """Beside a struct in an annotation: how pydantic checks, writes and documents it."""

    def __init__(self, kind: Any) -> None:
        import msgspec

        self.kind, self.msgspec = kind, msgspec
        msgspec.json.schema_components([kind])  # what it cannot read is said at once

    def check(self, value: Any) -> Any:
        convert = self.msgspec.convert
        try:
            return convert(_opened(value), self.kind, from_attributes=True, str_keys=True)
        except self.msgspec.ValidationError as error:
            raise _error(error, value) from None

    def __get_pydantic_core_schema__(self, _source: Any, _handler: Any) -> Any:
        write = core_schema.plain_serializer_function_ser_schema(self.msgspec.to_builtins)
        return core_schema.no_info_plain_validator_function(self.check, serialization=write)

    def __get_pydantic_json_schema__(self, _core: Any, handler: Any) -> Any:
        generator = handler.generate_json_schema
        (top,), parts = self.msgspec.json.schema_components([self.kind], ref_template="{name}")
        refs = {name: generator.get_cache_defs_ref_schema(f"{name}:{hash(repr(part))}") for name, part in parts.items()}

        def linked(node: Any) -> Any:
            if isinstance(node, list):
                return [*map(linked, node)]
            if not isinstance(node, dict):
                return node
            return {key: refs[one][1]["$ref"] if key == "$ref" else linked(one) for key, one in node.items()}

        for name, part in parts.items():
            generator.definitions[refs[name][0]] = linked(part)
        return linked(top)


def marked(annotation: Any) -> Any:
    """The same type, whose structs pydantic understands."""
    if isinstance(annotation, _StreamAlias):
        return _StreamAlias(annotation.format_cls, marked(annotation.item_type))
    if is_struct(annotation):
        return Annotated[annotation, Struct(annotation)]
    if not _has_struct(annotation):
        return annotation
    origin, inside = get_origin(annotation), get_args(annotation)
    if origin is Annotated:
        if any(isinstance(one, Struct) for one in inside[1:]):
            return annotation
        return Annotated[marked(inside[0]), *inside[1:]]
    parts = tuple(map(marked, inside))
    return reduce(or_, parts) if origin in (UnionType, Union) else origin[parts]


def parameter(given: "Parameter") -> "Parameter":
    """A struct is read from the body, like a schema."""
    if not _has_struct(given.annotation):
        return given
    annotation: Any = marked(given.annotation)
    sources = [one for one in (*getattr(annotation, "__metadata__", ()), given.default) if isinstance(one, Param)]
    if any(type(one) is not Body for one in sources):
        raise ConfigError(f"`{given}`: a msgspec struct is for JSON, use a Schema for anything else")
    return given.replace(annotation=annotation if sources else Annotated[annotation, Body(...)])


def response(declared: Any, options: dict[str, Any]) -> Any:
    kinds = declared.values() if isinstance(declared, dict) else (declared,)
    if not any(_has_struct(getattr(kind, "item_type", kind)) for kind in kinds):
        return declared
    if any(options.get(name) for name in ("by_alias", "exclude_unset", "exclude_defaults", "exclude_none")):
        raise ConfigError(
            "`exclude_...` and `by_alias` are for a Schema: a msgspec struct has `omit_defaults` and `rename`"
        )
    return {code: marked(kind) for code, kind in declared.items()} if isinstance(declared, dict) else marked(declared)


# without pydantic


def _alone(field: Any) -> tuple[Any, bool] | None:
    """The struct, and whether there is a list of it, when it is all there is."""
    annotation, marks = field.annotation, field.metadata
    if get_origin(annotation) is list:
        if marks or get_origin(annotation := get_args(annotation)[0]) is not Annotated:
            return None
        annotation, *marks = get_args(annotation)
        many = True
    else:
        many = False
    is_alone = is_struct(annotation) and len(marks) == 1 and isinstance(marks[0], Struct)
    return (annotation, many) if is_alone else None


@cache
def _decoder(model: Any) -> tuple[str, Any] | None:
    name = getattr(model, "__read_from_single_attr__", None)
    if not name or not (alone := _alone(model.model_fields[name])):
        return None
    import msgspec

    kind, many = alone
    many_of: Any = list[kind] if many else kind  # type: ignore[valid-type]
    return name, msgspec.json.Decoder(many_of).decode


def read(model: Any, request: Any, api: Any) -> Any:
    """The body, or None when it is for ninja: it is wrong, or needs more than msgspec."""
    if not (found := _decoder(model)) or type(api.parser).parse_body is not Parser.parse_body:
        return None
    name, decode = found
    try:
        return model.model_construct(**{name: decode(request.body)})
    except ValueError:  # ninja's errors are those that are known
        return None


class _Left(Exception):
    """What msgspec cannot read by itself in an object of Django."""


def _reader(kind: Any, model: Any, above: tuple[Any, ...] = ()) -> Any:
    """`kind`, or a struct that writes the same and reads related objects without a manager for each."""
    import msgspec

    config = kind.__struct_config__
    if kind in above:
        raise _Left
    fields: list[Any] = []
    names: dict[str, str] = {}
    is_same = True
    for field in msgspec.structs.fields(kind):
        name, declared = field.name, field.type
        relation: Any = None if is_column(model, name) else getattr_static(model, name, None)
        if isinstance(relation, ReverseManyToOneDescriptor):
            related: Any = relation.rel
            if isinstance(relation, ManyToManyDescriptor) and not relation.reverse:
                related = related.model
            else:
                related = related.related_model
            if get_origin(declared) is not list or not is_struct(get_args(declared)[0]):
                raise _Left
            if not (attribute := list_of(model, name)):
                raise _Left
            inside: Any = _reader(get_args(declared)[0], related, (*above, kind))
            name, declared, is_same = attribute, list[inside], False
        elif type(relation) in (ForwardManyToOneDescriptor, ForwardOneToOneDescriptor, ReverseOneToOneDescriptor):
            is_reverse = type(relation) is ReverseOneToOneDescriptor
            related = relation.related.related_model if is_reverse else relation.field.remote_field.model
            choices = [one for one in (get_args(declared) or (declared,)) if one is not type(None)]
            if len(choices) != 1 or not is_struct(choices[0]):
                raise _Left
            inside = _reader(choices[0], related, (*above, kind))
            if inside is not choices[0]:
                declared, is_same = (inside | None if get_args(declared) else inside), False
        names[name] = field.encode_name
        if field.default is not msgspec.NODEFAULT:
            fields.append((name, declared, field.default))
        elif field.default_factory is not msgspec.NODEFAULT:
            fields.append((name, declared, msgspec.field(default_factory=field.default_factory)))
        else:
            fields.append((name, declared))
    if is_same:
        return kind
    if hasattr(kind, "__post_init__") or config.tag is not None or config.array_like:
        raise _Left
    return msgspec.defstruct(kind.__name__, fields, rename=names, omit_defaults=config.omit_defaults, kw_only=True)


@cache
def _written(model: Any) -> tuple[Any, bool] | None:
    fields = getattr(model, "model_fields", None)  # else ninja has nothing to check
    return _alone(fields["response"]) if fields else None


@cache
def _converted(kind: Any, many: bool, model: Any) -> Any:
    """What to make of the answer before it is written."""
    if issubclass(model, Model):
        try:
            kind = _reader(kind, model)
        except _Left:
            return None
    return list[kind] if many else kind


@cache
def _tools() -> "tuple[Any, Any, type[msgspec.ValidationError]]":
    import msgspec

    return msgspec.convert, msgspec.json.Encoder().encode, msgspec.ValidationError


def write(model: Any, result: Any) -> bytes | None:
    """The answer, or None when it is for ninja."""
    if not (found := _written(model)):
        return None
    kind, many = found
    if many:
        if not isinstance(result, list | QuerySet):
            return None
        result = result if type(result) is list else [*result]
        kinds = {*map(type, result)}
        if len(kinds) > 1:
            return None
        one: Any = kinds.pop() if kinds else dict
    else:
        one = type(result)
    if (into := _converted(kind, many, one)) is None:
        return None
    convert, encode, wrong = _tools()
    try:
        content: bytes = encode(convert(result, into, from_attributes=True, str_keys=True))
    except wrong:
        return None
    return content
