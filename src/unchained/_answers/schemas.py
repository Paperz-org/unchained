"""
The plan of a schema, and the schema that pydantic uses for its dictionaries.

ninja puts Python code around each of its schemas, to read objects. Dictionaries need none of it, and most answers
need no object of the schema either: only its options, or its code, can tell the difference.
"""

from functools import cache
from typing import Any, NamedTuple, get_args, get_origin

from django.db.models import Model
from ninja import Schema
from ninja.orm.fields import create_m2m_link_type
from pydantic_core import SchemaSerializer, SchemaValidator

from .._patches.django.models import is_column
from .._patches.ninja.input import is_ninja, is_simple, validator
from . import values
from .plans import Plan, may_miss, relation

#: The types that `json` and pydantic write alike: they don't for dates
_NATIVE = {"int", "float", "bool", "str"}
#: Those that pydantic treats alike whether ninja is there or not
_PLAIN = {"any", "bool", "date", "datetime", "decimal", "float", "int", "none", "str", "time", "timedelta", "uuid"}
#: What an object of a schema may do besides holding values
_CODE = ("custom_init", "post_init", "serialization")
#: Reads the key of an object for a `ModelSchema`, which has a class of its own for each type of key
_KEY_OF: Any = vars(create_m2m_link_type(int))["_validate"].__func__.__code__


class Writer(NamedTuple):
    """How to check an answer and write it."""

    #: to make dictionaries first, when the answer is made of objects of Django
    plan: Plan | None
    validate: Any
    serializer: Any
    #: writes as `json` and Django do, None when some values may differ
    as_json: Any
    is_native: bool
    #: whether it may hold values of any type
    is_loose: bool


class _Left(Exception):
    """What ninja does and this does not: a method of the schema, a property, a relation of another package..."""


class _Planner:
    def __init__(self, definitions: Any, makes_objects: bool) -> None:
        self.definitions = {one["ref"]: one for one in definitions}
        self.makes_objects = makes_objects
        self.open: list[str] = []

    def object(self, node: Any, model: Any) -> tuple[Any, Plan]:
        """A schema of ninja, for an object of `model`."""
        if node["type"] == "definition-ref":
            ref = node["schema_ref"]
            if ref in self.open or "serialization" in node:
                raise _Left
            self.open.append(ref)
            try:
                return self.object(self.definitions[ref], model)
            finally:
                self.open.pop()
        if node["type"] in ("nullable", "default"):
            inside, plan = self.object(node["schema"], model)
            return {**node, "schema": inside}, plan
        if not is_ninja(node) or "serialization" in node:
            raise _Left
        schema, core = node["function"]["function"].__self__, node["schema"]
        if {*schema.__pydantic_decorators__.model_validators} != {"_run_root_validator"} or not is_simple(schema):
            raise _Left
        if core["type"] != "model" or core["schema"]["type"] != "model-fields":
            raise _Left
        fields: dict[str, Any] = {}
        read: dict[str, str] = {}
        ones: dict[str, Plan] = {}
        many: dict[str, Plan] = {}
        for name, field in core["schema"]["fields"].items():
            attribute = field.get("validation_alias", name)
            inside = field["schema"]
            if is_column(model, attribute):
                if self.definitions and "definition-ref" in repr(inside):
                    raise _Left
                read[attribute] = attribute
            elif found := relation(model, attribute):
                target, is_list = found
                inside, plan = self.many(inside, target) if is_list else self.object(inside, target)
                known = many if is_list else ones
                if known.setdefault(attribute, plan) is not plan:
                    raise _Left  # read twice, in two ways
            else:
                raise _Left
            fields[name] = {**field, "schema": inside}
        plan = Plan(model, tuple(read.items()), _parts(ones), _parts(many))
        return self.dictionary(core, fields, plan) or self.instance(core, fields), plan

    def many(self, node: Any, model: Any) -> tuple[Any, Plan]:
        if node["type"] in ("nullable", "default"):
            inside, plan = self.many(node["schema"], model)
            return {**node, "schema": inside}, plan
        if node["type"] != "list" or "items_schema" not in node or "serialization" in node:
            raise _Left
        if _is_key(node["items_schema"]):
            return {**node, "items_schema": {"type": "any"}}, _keys(model)
        inside, plan = self.object(node["items_schema"], model)
        return {**node, "items_schema": inside}, plan

    def instance(self, core: Any, fields: Any) -> Any:
        """Makes an object of the schema."""
        # what is used twice is written twice
        kept = {name: value for name, value in core.items() if name != "ref"}
        return {**kept, "schema": {**core["schema"], "fields": fields}}

    def dictionary(self, core: Any, fields: Any, plan: Plan) -> Any:
        """The same without the object, unless something could tell."""
        if self.makes_objects or any(core.get(option) for option in _CODE) or core["schema"].get("computed_fields"):
            return None
        typed = {}
        for name, field in fields.items():
            attribute, inside = field.get("validation_alias", name), field["schema"]
            if is_column(plan.model, attribute):
                if "'serialization'" in repr(inside):  # one that writes itself may be a method, and gets the object
                    return None
            elif may_miss(plan.model, attribute):
                return None
            if inside["type"] == "default":  # each value is there
                if inside.get("on_error", "raise") != "raise":
                    return None
                inside = inside["schema"]
            options = {option: value for option, value in field.items() if option != "frozen"}
            typed[name] = {**options, "type": "typed-dict-field", "schema": inside, "required": True}
        config = {"config": core["config"]} if "config" in core else {}
        return {"type": "typed-dict", "fields": typed, **config}


def _is_key(node: Any) -> bool:
    function = node["function"]["function"] if node["type"] == "function-plain" else None
    return getattr(getattr(function, "__func__", None), "__code__", None) is _KEY_OF


@cache
def _keys(model: Any) -> Plan:
    """The keys alone, as `ModelSchema` answers a many-to-many field."""
    key = model._meta.pk
    if model.pk is not Model.pk or not is_column(model, key.attname):
        raise _Left
    return Plan(model, ((key.attname, key.attname),), is_key=True)


def _parts(found: dict[str, Plan]) -> tuple[tuple[str, str, Plan], ...]:
    return tuple((name, name, plan) for name, plan in found.items())


def _types(schema: Any) -> set[str]:
    """Those of the values in a field."""
    if "serialization" in schema:
        return {"any"}
    match schema["type"]:
        case "nullable" | "default" | "model":
            return _types(schema["schema"])
        case "list":
            return _types(schema.get("items_schema", {"type": "any"}))
        case "dict" if _types(schema.get("keys_schema", {"type": "any"})) == {"str"}:
            return _types(schema.get("values_schema", {"type": "any"}))
        case "model-fields" | "typed-dict" if not schema.get("computed_fields"):
            return set[str]().union(*(_types(field["schema"]) for field in schema["fields"].values()))
    return {schema["type"]}


def _writer(core: Any, plan: Plan | None, config: Any = None) -> Writer | None:
    has_objects = "'type': 'model'" in repr(core)
    make: Any = SchemaValidator
    validate = validator(core) if has_objects else make(core, config).validate_python
    if validate is None:
        return None
    write: Any = SchemaSerializer
    # else pydantic takes the one that a class already has, which expects objects inside
    serializer = write(core, config, _use_prebuilt=False) if has_objects else write(core, config)
    types = _types(core)
    is_loose = not has_objects and plan is None and not types.isdisjoint({"any", "dict"})
    as_json = None if is_loose else values.serializer(core, config)
    return Writer(plan, validate, serializer, as_json, types <= _NATIVE, is_loose)


def _declared(kind: Any) -> bool:
    return isinstance(kind, type) and issubclass(kind, Schema) and kind.__pydantic_complete__


@cache
def _of_model(schema: Any, model: Any, many: bool, makes_objects: bool) -> Writer | None:
    core = schema.__pydantic_core_schema__
    definitions = core["definitions"] if core["type"] == "definitions" else []
    try:
        inside, plan = _Planner(definitions, makes_objects).object(core["schema"] if definitions else core, model)
    except _Left:
        return None
    return _writer({"type": "list", "items_schema": inside} if many else inside, plan)


@cache
def of_objects(response_model: Any, model: Any, many: bool, makes_objects: bool = False) -> Writer | None:
    """For objects of a model, or for a list of them."""
    field = response_model.model_fields["response"]
    if field.metadata or (get_origin(field.annotation) is list) is not many:
        return None
    schema = get_args(field.annotation)[0] if many else field.annotation
    return _of_model(schema, model, many, makes_objects) if _declared(schema) else None


@cache
def of_page(response_model: Any, held: tuple[tuple[str, Any], ...], makes_objects: bool) -> tuple[Writer, Any] | None:
    """For a dictionary that holds lists of objects among plain values, as a page does; with the plan of each list."""
    schema = response_model.model_fields["response"].annotation
    if response_model.model_fields["response"].metadata or not _declared(schema) or not is_simple(schema):
        return None
    core = schema.__pydantic_core_schema__
    definitions = core["definitions"] if core["type"] == "definitions" else []
    node = core["schema"] if definitions else core
    if node["type"] == "definition-ref":
        node = next(one for one in definitions if one["ref"] == node["schema_ref"])
    if not is_ninja(node) or {*schema.__pydantic_decorators__.model_validators} != {"_run_root_validator"}:
        return None
    core, models, fields, plans = node["schema"], dict(held), {}, {}
    if core["type"] != "model" or core["schema"]["type"] != "model-fields":
        return None
    planner = _Planner(definitions, makes_objects)
    try:
        for name, field in core["schema"]["fields"].items():
            key, inside = field.get("validation_alias", name), field["schema"]
            if not isinstance(key, str):
                return None
            if key in models:
                inside, plans[key] = planner.many(inside, models[key])
            elif not _is_plain(inside):
                return None
            fields[name] = {**field, "schema": inside}
    except _Left:
        return None
    writer = _writer(planner.instance(core, fields), None) if plans.keys() == models.keys() else None
    return (writer, plans) if writer else None


def planned(schema: Any, model: Any) -> Plan | None:
    """What a list of `schema` reads of a model."""
    writer = _of_model(schema, model, True, False) if _declared(schema) else None
    return writer and writer.plan


def _is_plain(schema: Any) -> bool:
    if "serialization" in schema:
        return False
    inside = [schema[name] for name in ("schema", "items_schema", "keys_schema", "values_schema") if name in schema]
    return schema["type"] in _PLAIN | {"default", "nullable", "list", "dict"} and all(map(_is_plain, inside))


class _Values:
    """
    A schema for what is not an object of Django: dictionaries, and objects of the schema itself.

    ninja's code calls methods, reads files and managers. None of these pass for a plain value, so they are refused
    here and left to it, as are objects of any other class. A list has to be one: an iterator is read only once.
    """

    def __init__(self, definitions: Any) -> None:
        self.definitions = {one["ref"]: one for one in definitions}
        self.open: list[str] = []

    def of(self, node: Any) -> Any:
        if written := node.get("serialization"):  # it gets the same value
            return {
                **self.of({key: one for key, one in node.items() if key != "serialization"}),
                "serialization": written,
            }
        kind = node["type"]
        if kind == "definition-ref":
            if node["schema_ref"] in self.open:
                raise _Left
            self.open.append(node["schema_ref"])
            try:
                return self.of(self.definitions[node["schema_ref"]])
            finally:
                self.open.pop()
        if kind in ("nullable", "default", "function-after"):
            return {**node, "schema": self.of(node["schema"])}
        if kind == "list" and "items_schema" in node:
            return {**node, "items_schema": self.of(node["items_schema"]), "strict": True}
        if is_ninja(node):
            return self.schema(node["function"]["function"].__self__, node["schema"])
        if kind != "any" and _is_plain(node):
            return {**node, "strict": True} if kind == "list" else node
        raise _Left

    def schema(self, schema: Any, core: Any) -> Any:
        if (
            not is_simple(schema)
            or {*schema.__pydantic_decorators__.model_validators} != {"_run_root_validator"}
            or core["type"] != "model"
            or core["schema"]["type"] != "model-fields"
            or core.get("custom_init")
        ):
            raise _Left
        fields = {}
        for name, field in core["schema"]["fields"].items():
            alias = field.get("validation_alias", name)
            # of an object, ninja would read that attribute, or follow the path
            if alias != name and ("." in alias or alias in core["schema"]["fields"] or hasattr(schema, alias)):
                raise _Left
            fields[name] = {**field, "schema": self.of(field["schema"])}
        # what is used twice is written twice
        kept = {name: value for name, value in core.items() if name != "ref"}
        config = {**core.get("config", {}), "from_attributes": False}
        inside = {**core["schema"], "fields": fields, "from_attributes": False}
        return {**kept, "config": config, "schema": inside, "revalidate_instances": "always"}


@cache
def of_values(response_model: Any) -> Writer | None:
    """For what holds no object of Django, when a schema is declared for it."""
    core = response_model.__pydantic_core_schema__
    definitions = core["definitions"] if core["type"] == "definitions" else []
    core = core["schema"] if definitions else core
    if not is_ninja(core) or response_model.model_fields["response"].metadata:
        return None
    core = core["schema"]
    try:
        inside = _Values(definitions).of(core["schema"]["fields"]["response"]["schema"])
    except _Left:
        return None
    return _writer(inside, None, core.get("config"))


@cache
def of_data(response_model: Any) -> Writer | None:
    """For a response declared without a schema: `dict`, `list[int]`, `str`..."""
    core = response_model.__pydantic_core_schema__
    while core["type"] != "model":
        if not is_ninja(core):
            return None
        core = core["schema"]
    schema = core["schema"]["fields"]["response"]["schema"]
    if response_model.model_fields["response"].metadata or not _is_plain(schema):
        return None
    return _writer(schema, None, core.get("config"))
