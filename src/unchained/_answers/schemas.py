"""
How pydantic checks and writes an answer, with the schema that a view declares and what the view returns.

ninja puts Python code around each of its schemas, to read any object: resolvers, relations, files. Most answers need
none of it. So a schema is prepared here for what the view returned, once, from the core schema that pydantic made:

- for objects of Django (`of_objects`, `of_page`), the schema says which attributes are read, its `Plan`. They are
  put in dictionaries, which pydantic then checks.
- for dictionaries, plain values and objects of the schemas (`of_values`), only ninja's code is taken out.

Two rules keep the answers those of ninja:

- What is not understood is left to ninja: see `nodes`.
- Code sees real objects. A schema with validators that look around, serializers or computed fields is given objects
  of the declared schemas, all the way down, as with ninja; so is one with options about how it is written. Only a
  schema that holds values and nothing more is written from its dictionary: nothing can tell the difference.

Preparing takes a few milliseconds for each schema, at its first answer. A schema used in several places is prepared
once for each model that it reads.
"""

from collections.abc import Callable
from typing import Any, NamedTuple, get_args, get_origin

from django.db.models import Model
from ninja import Schema
from ninja.orm.fields import create_m2m_link_type
from pydantic_core import SchemaSerializer, SchemaValidator

from .._keeping import with_its_class
from .._patches.django.models import is_column
from .nodes import Left, closed, every, is_ninja, is_simple, key_of, method_of, opened, rebuilt, understood
from .plans import Plan, dictionaries, may_miss, relation

#: The values that pydantic treats alike whether ninja is there or not
_PLAIN = {"bool", "date", "datetime", "decimal", "float", "int", "none", "str", "time", "timedelta", "uuid"}
#: The options of a class that count alike for a dictionary and for an object
_OF_VALUES = {
    *(
        "title",
        "from_attributes",
        "validate_by_name",
        "validate_by_alias",
        "validate_default",
        "loc_by_alias",
        "hide_input_in_errors",
    ),
    *("str_max_length", "str_min_length", "str_strip_whitespace", "str_to_lower", "str_to_upper", "regex_engine"),
    *("allow_inf_nan", "coerce_numbers_to_str", "cache_strings", "validation_error_cause"),
}
#: Those that only change how an object is written
_OF_OBJECTS = {
    *("ser_json_timedelta", "ser_json_temporal", "ser_json_bytes", "ser_json_inf_nan"),
    *("polymorphic_serialization", "serialize_by_alias", "revalidate_instances"),
}
#: Nodes with fields of their own: code inside only sees these
_ALONE = {"model", "dataclass", "typed-dict", "definition-ref"}
#: Reads the key of an object for a `ModelSchema`, which has a class of its own for each type of key
_KEY_OF: Any = getattr(method_of(create_m2m_link_type(int), "_validate"), "__code__", object())
#: pydantic takes the validator that a class already has, with ninja's code, unless told otherwise
CAN_REBUILD = "_use_prebuilt" in (SchemaValidator.__text_signature__ or "")


class Refused(Exception):
    """A value that is wrong, or cannot be read: ninja says why."""


class Writer(NamedTuple):
    """How to check an answer and write it."""

    #: to make dictionaries first, when the answer is made of objects of Django; by key for a page
    plan: Plan | dict[str, Plan] | None
    validate: Any
    serializer: Any
    #: whether it is only values, in lists and dictionaries: there is no schema, so no code of the user
    is_data: bool = False

    def checked(self, value: Any, context: dict[str, Any]) -> Any:
        """What to write. Whatever stops it, ninja reads the value again and says why."""
        try:
            if isinstance(self.plan, dict):
                value = {**value, **{key: dictionaries(value[key], plan) for key, plan in self.plan.items()}}
            elif self.plan:
                value = dictionaries(value, self.plan)
            return self.validate(value, context=context)
        except Exception as error:
            raise Refused from error


def rebuilt_validator(core: Any, config: Any = None) -> Any:
    """A validator made of `core` alone, or None with a version of pydantic that cannot make it."""
    make: Any = SchemaValidator
    return make(core, config, _use_prebuilt=False) if CAN_REBUILD else None


def _writer(core: Any, plan: Any = None, config: Any = None, is_data: bool = False) -> Writer | None:
    validator: Any = SchemaValidator
    serializer: Any = SchemaSerializer
    if all(node["type"] != "model" for node in every(core)):
        return Writer(plan, validator(core, config).validate_python, serializer(core, config), is_data)
    if not (rebuilt := rebuilt_validator(core, config)):
        return None
    return Writer(plan, rebuilt.validate_python, serializer(core, config, _use_prebuilt=False))


def _looks_around(node: Any) -> bool:
    """Whether a field has code that may see more than its value, or that is given its object."""
    understood(node, "serialization")
    if "serialization" in node:
        return True
    if node["type"] in _ALONE or is_ninja(node):
        return False
    if "function" in node and node["function"]["type"] != "no-info":
        return True
    found: list[bool] = []
    rebuilt(node, lambda one: found.append(_looks_around(one)))
    return any(found)


def _has_code(core: Any) -> bool:
    """Whether a schema does more than holding its values: then it has to be a real object, as those inside."""
    fields = core["schema"]["fields"].values()
    found = ["serialization_exclude_if" in field or _looks_around(field["schema"]) for field in fields]
    options = ("custom_init", "post_init", "serialization")
    return any(found) or any(map(core.get, options)) or bool(core["schema"].get("computed_fields"))


def _of_schema(node: Any) -> tuple[Any, Any]:
    """A schema of ninja and its node without ninja's code, when this code does nothing."""
    if not is_ninja(node):
        raise Left
    understood(node)
    schema, core = node["function"]["function"].__self__, node["schema"]
    if {*schema.__pydantic_decorators__.model_validators} != {"_run_root_validator"} or not is_simple(schema):
        raise Left
    understood(core, "serialization")
    if core["type"] != "model" or core["schema"]["type"] != "model-fields":
        raise Left
    understood(core["schema"])
    for field in core["schema"]["fields"].values():
        understood(field)
    return schema, core


def _holds_values(core: Any) -> bool:
    """Whether its options count alike for a dictionary. Raises `Left` for those that change what is read."""
    config = (core.get("config") or {}).keys()
    if not config <= _OF_VALUES | _OF_OBJECTS or core.get("strict"):
        raise Left
    return config <= _OF_VALUES


def _instance(core: Any, fields: Any, **options: Any) -> Any:
    """Makes an object of the schema."""
    kept = {name: value for name, value in core.items() if name != "ref"}
    return {**kept, **options, "schema": {**core["schema"], "fields": fields}}


class _Planner:
    """The plan of a schema for objects of a model, and the core schema for the dictionaries that come from it."""

    def __init__(self, core: Any, makes_objects: bool) -> None:
        self.top, self.definitions = opened(core)
        self.makes_objects = makes_objects
        #: by definition, model, and whether objects are made: the name of what was prepared, and its plan
        self.known: dict[Any, tuple[str, Plan]] = {}
        self.made: list[Any] = []
        self.open: list[str] = []
        self.keeps_definitions = False

    def finished(self, core: Any) -> Any:
        return closed(core, [*self.made, *(self.definitions.values() if self.keeps_definitions else ())])

    def once(self, node: Any, model: Any, objects: bool) -> tuple[Any, Plan]:
        """A definition, prepared the first time it is used."""
        understood(node)
        ref = node["schema_ref"]
        if ref in self.open:
            raise Left  # a schema inside itself has no end, and no plan
        key = ref, model, objects
        if key not in self.known:
            self.open.append(ref)
            made, plan = self.object(self.definitions[ref], model, objects)
            self.open.pop()
            name = f"{ref}#{len(self.made)}"
            self.made.append({**made, "ref": name})
            self.known[key] = name, plan
        name, plan = self.known[key]
        return {"type": "definition-ref", "schema_ref": name}, plan

    def object(self, node: Any, model: Any, objects: bool) -> tuple[Any, Plan]:
        """A schema of ninja, for an object of `model`."""
        if node["type"] == "definition-ref":
            return self.once(node, model, objects)
        if node["type"] in ("nullable", "default"):
            understood(node)
            inside, plan = self.object(node["schema"], model, objects)
            return {**node, "schema": inside}, plan
        _, core = _of_schema(node)
        # a dictionary would take the options of what holds it for its own
        objects = not _holds_values(core) or _has_code(core) or objects
        fields: dict[str, Any] = {}
        read: dict[str, str] = {}
        ones: dict[str, Plan] = {}
        many: dict[str, Plan] = {}
        for name, field in core["schema"]["fields"].items():
            attribute = key_of(core, name)
            inside = field["schema"]
            if is_column(model, attribute):
                self.keeps_definitions |= any(one["type"] == "definition-ref" for one in every(inside))
                read[attribute] = attribute
            elif found := relation(model, attribute):
                target, is_list = found
                inside, plan = (self.many if is_list else self.object)(inside, target, objects)
                known = many if is_list else ones
                if known.setdefault(attribute, plan) is not plan:
                    raise Left  # read twice, in two ways
            else:
                raise Left
            fields[name] = {**field, "schema": inside}
        plan = Plan(model, tuple(read.items()), _parts(ones), _parts(many))
        # a dictionary has no defaults, and may lack the object of a relation that Django does not find
        can_hold = not objects and not any(may_miss(model, name) for name in ones)
        return (can_hold and _dictionary(core, fields)) or _instance(core, fields), plan

    def many(self, node: Any, model: Any, objects: bool) -> tuple[Any, Plan]:
        understood(node)
        if node["type"] in ("nullable", "default"):
            inside, plan = self.many(node["schema"], model, objects)
            return {**node, "schema": inside}, plan
        if node["type"] != "list" or "items_schema" not in node:
            raise Left
        if _is_key(node["items_schema"]):
            return {**node, "items_schema": {"type": "any"}}, _keys(model)
        inside, plan = self.object(node["items_schema"], model, objects)
        return {**node, "items_schema": inside}, plan

    def page(self, held: dict[str, Any]) -> tuple[Any, dict[str, Plan]]:
        """A schema for a dictionary that has lists of objects under the keys of `held`."""
        node = self.top
        if node["type"] == "definition-ref":
            node = self.definitions[node["schema_ref"]]
        _, core = _of_schema(node)
        objects = not _holds_values(core) or _has_code(core) or self.makes_objects
        fields, plans = {}, {}
        for name, field in core["schema"]["fields"].items():
            key, inside = key_of(core, name), field["schema"]
            if key in held:
                inside, plans[key] = self.many(inside, held[key], objects)
            else:
                inside = _data(inside)
            fields[name] = {**field, "schema": inside}
        if plans.keys() != held.keys():
            raise Left
        return _instance(core, fields), plans


def _dictionary(core: Any, fields: Any) -> Any:
    """The same as a schema, without making an object of it."""
    typed = {}
    for name, field in fields.items():
        inside = field["schema"]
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


@with_its_class
def _keys(model: Any) -> Plan:
    """The keys alone, as `ModelSchema` answers a many-to-many field."""
    key = model._meta.pk
    if model.pk is not Model.pk or not is_column(model, key.attname):
        raise Left
    return Plan(model, ((key.attname, key.attname),), is_key=True)


def _parts(found: dict[str, Plan]) -> tuple[tuple[str, str, Plan], ...]:
    return tuple((name, name, plan) for name, plan in found.items())


def _data(node: Any, is_inside: bool = False) -> Any:
    """
    A node that only has values, lists and dictionaries of them; `Any` only inside one, as ninja would call it if it
    is a function. A list has to be one: an iterator is read only once, so it is for ninja.
    """
    kind = node["type"]
    if kind not in _PLAIN | {"nullable", "default", "list", "dict"} and not (is_inside and kind == "any"):
        raise Left
    is_inside = is_inside or kind in ("list", "dict")
    made = rebuilt(node, lambda one: _data(one, is_inside))
    return {**made, "strict": True} if kind == "list" else made


class _Values:
    """
    A schema for what is not an object of Django: dictionaries, and objects of the schema itself.

    ninja's code calls methods, reads files and managers. None of these pass for a plain value, so they are refused
    here and left to it, as are objects of any other class.
    """

    def __init__(self, definitions: Any) -> None:
        self.definitions = definitions
        #: those that were prepared, None for one that is being prepared: it may be inside itself
        self.made: dict[str, Any] = {}

    def of(self, node: Any) -> Any:
        if written := node.get("serialization"):  # it gets the same value
            alone = {key: one for key, one in node.items() if key != "serialization"}
            return {**self.of(alone), "serialization": written}
        kind = node["type"]
        if kind == "definition-ref":
            understood(node)
            if (ref := node["schema_ref"]) not in self.made:
                self.made[ref] = None
                self.made[ref] = {**self.of(self.definitions[ref]), "ref": ref}
            return node
        if kind in ("nullable", "default", "function-after", "list"):
            made = rebuilt(node, self.of)
            return {**made, "strict": True} if kind == "list" else made
        return self.schema(node) if is_ninja(node) else _data(node)

    def schema(self, node: Any) -> Any:
        schema, core = _of_schema(node)
        if core.get("custom_init"):
            raise Left
        fields = {}
        for name, field in core["schema"]["fields"].items():
            alias = key_of(core, name)
            # of an object, ninja would read that attribute, or follow the path
            if alias != name and ("." in alias or alias in core["schema"]["fields"] or hasattr(schema, alias)):
                raise Left
            fields[name] = {**field, "schema": self.of(field["schema"])}
        config = {**core.get("config", {}), "from_attributes": False}
        made = _instance(core, fields, config=config, revalidate_instances="always")
        made["schema"]["from_attributes"] = False
        return made


def _declared(kind: Any) -> bool:
    return isinstance(kind, type) and issubclass(kind, Schema) and kind.__pydantic_complete__


def _or_none(prepare: Callable[[], Writer | None]) -> Writer | None:
    try:
        return prepare()
    except Left:
        return None


@with_its_class
def _of_model(schema: Any, model: Any, many: bool, makes_objects: bool) -> Writer | None:
    def prepare() -> Writer | None:
        planner = _Planner(schema.__pydantic_core_schema__, makes_objects)
        inside, plan = planner.object(planner.top, model, makes_objects)
        return _writer(planner.finished({"type": "list", "items_schema": inside} if many else inside), plan)

    return _or_none(prepare)


@with_its_class
def of_objects(response_model: Any, model: Any, many: bool, makes_objects: bool = False) -> Writer | None:
    """For objects of a model, or for a list of them."""
    field = response_model.model_fields["response"]
    if field.metadata or (get_origin(field.annotation) is list) is not many:
        return None
    schema = get_args(field.annotation)[0] if many else field.annotation
    return _of_model(schema, model, many, makes_objects) if _declared(schema) else None


@with_its_class
def of_page(response_model: Any, held: tuple[tuple[str, Any], ...], makes_objects: bool) -> Writer | None:
    """For a dictionary that holds lists of objects among plain values, as a page does."""
    field = response_model.model_fields["response"]
    if field.metadata or not _declared(field.annotation):
        return None

    def prepare() -> Writer | None:
        planner = _Planner(field.annotation.__pydantic_core_schema__, makes_objects)
        core, plans = planner.page(dict(held))
        return _writer(planner.finished(core), plans)

    return _or_none(prepare)


def planned(schema: Any, model: Any) -> Plan | None:
    """What a list of `schema` reads of a model."""
    writer = _of_model(schema, model, True, False) if _declared(schema) else None
    return writer.plan if writer and isinstance(writer.plan, Plan) else None


@with_its_class
def of_values(response_model: Any) -> Writer | None:
    """For what holds no object of Django: dictionaries, lists, and objects of the schemas that are declared."""
    if response_model.model_fields["response"].metadata:
        return None

    def prepare(is_data: bool) -> Writer | None:
        top, definitions = opened(response_model.__pydantic_core_schema__)
        _, core = _of_schema(top)
        node, config = core["schema"]["fields"]["response"]["schema"], core.get("config")
        if is_data:
            return _writer(_data(node, True), config=config, is_data=True)
        values = _Values(definitions)
        made = values.of(node)
        return _writer(closed(made, [*values.made.values()]), config=config)

    return _or_none(lambda: prepare(True)) or _or_none(lambda: prepare(False))


def holds_data(response_model: Any) -> bool:
    """Whether what is declared has only values, however they are held: a union, a tuple... but no schema."""
    core, _ = opened(response_model.__pydantic_core_schema__)
    node = core["schema"]["schema"]["fields"]["response"]["schema"]
    return not any("serialization" in one or one["type"] in _ALONE for one in every(node))
