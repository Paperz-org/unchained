"""
`msgspec.Struct` where a schema is expected: in the body of a request, and in an answer. It is not a patch: ninja (1.8)
only knows the classes of pydantic, and a struct is refused.

How it works: pydantic is told how to check a struct (`Struct`), so ninja does with it all it does with a schema:
errors, documentation, pages. When there is nothing else in the body or the answer, msgspec goes from the bytes to the
objects (`read`), and back (`write`), by itself.

What it costs: what msgspec refuses is read again by ninja, which says why. An answer made of structs is not checked
again: `Item(name=3)` is written as it is. msgspec is imported once a view uses it: without a struct, nothing here runs.
"""

import re
import sys
from functools import cache, reduce
from operator import or_
from types import UnionType
from typing import TYPE_CHECKING, Annotated, Any, NamedTuple, Union, cast, get_args, get_origin, get_type_hints

from django.db.models import Manager, Model, QuerySet
from django.db.models.fields.files import FieldFile
from ninja.errors import ConfigError
from ninja.params.models import Body, Param
from ninja.parser import Parser
from ninja.streaming import _StreamAlias
from pydantic import ValidationError
from pydantic_core import PydanticCustomError, core_schema

from ._answers.nodes import Left
from ._answers.plans import Plan, Rows, dictionaries, relation
from ._keeping import with_its_class
from ._patches.django.models import is_column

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
    """An object of Django as msgspec can read it: each attribute is what a schema of ninja would get."""

    def __init__(self, value: Any) -> None:
        self._value = value

    def __getattr__(self, name: str) -> Any:
        return _opened(getattr(self._value, name))


def _opened(value: Any) -> Any:
    """What `DjangoGetter` of ninja does with a value: lists for related objects, the address of a file, a call."""
    if isinstance(value, Manager):
        value = value.all()
    elif isinstance(value, FieldFile):
        return value.url if value else None
    elif callable(value) and not isinstance(value, type):
        value = value()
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

    def values(self, value: Any) -> Any:
        """What pydantic writes, as msgspec would."""
        return self.msgspec.to_builtins(_declared_only(value, self.kind), enc_hook=_tools().plain)

    def __get_pydantic_core_schema__(self, _source: Any, _handler: Any) -> Any:
        write = core_schema.plain_serializer_function_ser_schema(self.values)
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


class _Tools(NamedTuple):
    """What needs msgspec, which is imported late."""

    convert: Any
    encode: Any
    to_builtins: Any
    fields: Any
    wrong: "type[msgspec.ValidationError]"
    #: for what msgspec does not know, as `MsgspecRenderer` does
    plain: Any


@cache  # once for the process
def _tools() -> _Tools:
    import msgspec

    from .routing import plain

    encode = msgspec.json.Encoder(enc_hook=plain).encode
    return _Tools(msgspec.convert, encode, msgspec.to_builtins, msgspec.structs.fields, msgspec.ValidationError, plain)


@with_its_class
def _inside(kind: Any) -> tuple[Any, ...]:
    """A struct and all the classes with fields that it may hold: structs, dataclasses..."""
    found: dict[Any, None] = {}

    def look(annotation: Any) -> None:
        if isinstance(annotation, type) and annotation not in found and (fields := get_type_hints(annotation)):
            found[annotation] = None
            for one in fields.values():
                look(one)
        for one in get_args(annotation):
            look(one)

    look(kind)
    return tuple(found)


def _declared_only(value: Any, kind: Any, into: Any = None) -> Any:
    """
    The same structs, with only the fields that are declared.

    msgspec takes an object of a subclass for what it is, and writes all its fields. Only a class that has subclasses
    can have such objects: the answer is then turned into plain values, and read again as what is declared.
    """
    if not any(one.__subclasses__() for one in _inside(kind)):
        return value
    tools = _tools()
    return tools.convert(tools.to_builtins(value, enc_hook=tools.plain), into or kind)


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


@with_its_class
def _decoder(model: Any) -> tuple[str, Any] | None:
    name = getattr(model, "__read_from_single_attr__", None)
    if not name or not (alone := _alone(model.model_fields[name])):
        return None
    import msgspec

    kind, many = alone
    many_of: Any = list[kind] if many else kind  # type: ignore[valid-type]
    return name, msgspec.json.Decoder(many_of).decode


def read(model: Any, request: Any, api: Any) -> Any:
    """
    The body, or None when it is for ninja: it is wrong, or needs more than msgspec.

    Whatever stops msgspec, ninja reads the body again and says why: its errors are those that are known.
    """
    if not (found := _decoder(model)) or type(api.parser).parse_body is not Parser.parse_body:
        return None
    name, decode = found
    body = request.body  # too large, or lost on its way: this is not about JSON
    try:
        # msgspec skips what a struct does not have, and would not see that it is no text
        return model.model_construct(**{name: decode(body.decode())})
    except Exception:  # noqa: BLE001
        return None


class _Planner:
    """The plan of a struct: a struct that is used several times is planned once for each model."""

    def __init__(self) -> None:
        #: None for one that is being planned: a struct inside itself has no end
        self.known: dict[Any, Plan | None] = {}

    def of(self, kind: Any, model: Any) -> Plan:
        if (kind, model) not in self.known:
            self.known[kind, model] = None
            self.known[kind, model] = self.make(kind, model)
        if plan := self.known[kind, model]:
            return plan
        raise Left

    def make(self, kind: Any, model: Any) -> Plan:
        config = kind.__struct_config__
        if config.tag is not None or config.array_like:
            raise Left
        read: list[tuple[str, str]] = []
        ones: list[tuple[str, str, Plan]] = []
        many: list[tuple[str, str, Plan]] = []
        for field in _tools().fields(kind):
            name, key = field.name, field.encode_name
            if is_column(model, name):
                read.append((key, name))
                continue
            if not (found := relation(model, name)):
                raise Left
            target, is_list = found
            choices = [one for one in (get_args(field.type) or (field.type,)) if one is not type(None)]
            if len(choices) != 1 or not is_struct(choices[0]) or is_list is not (get_origin(field.type) is list):
                raise Left
            (many if is_list else ones).append((key, name, self.of(choices[0], target)))
        return Plan(model, tuple(read), tuple(ones), tuple(many))


@with_its_class
def _planned(kind: Any, model: Any) -> Plan | None:
    try:
        return _Planner().of(kind, model)
    except Left:
        return None


def planned(kind: Any, model: Any) -> Plan | None:
    """What a struct reads of a model."""
    return _planned(kind, model) if is_struct(kind) else None


@with_its_class
def _written(model: Any) -> tuple[Any, bool] | None:
    fields = getattr(model, "model_fields", None)  # else ninja has nothing to check
    return _alone(fields["response"]) if fields else None


def write(model: Any, result: Any) -> bytes | None:
    """The answer, or None when it is for ninja."""
    if not (found := _written(model)):
        return None
    kind, many = found
    if type(result) is Rows:
        one = result.model
    elif many:
        if not isinstance(result, list | QuerySet):
            return None
        result = result if type(result) is list else [*result]
        kinds = {*map(type, result)}
        if len(kinds) > 1:
            return None
        one = kinds.pop() if kinds else dict
    else:
        one = type(result)
    plan = planned(kind, one) if issubclass(one, Model) else None
    if issubclass(one, Model) and not plan:
        return None
    tools = _tools()
    into: Any = list[kind] if many else kind  # type: ignore[valid-type]
    try:
        data = dictionaries(result, plan) if plan else result
        made = tools.convert(data, into, from_attributes=True, str_keys=True)
        checked = made if plan else _declared_only(made, kind, into)
    except Exception:  # noqa: BLE001 - whatever stops it, ninja reads the value again and says why
        return None
    content: bytes = tools.encode(checked)
    return content
