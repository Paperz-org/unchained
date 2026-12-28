"""
The endpoints of a model.

ninja describes the model; Django's own model forms validate and save it. Whatever the
model enforces (unique fields, validators, `clean()`, existing relations) holds here too.
"""

import json
from collections.abc import Callable, Iterable
from functools import lru_cache
from typing import Any

from django.contrib.auth.base_user import AbstractBaseUser
from django.db import models, transaction
from django.db.models import Model, QuerySet
from django.forms import modelform_factory
from django.forms.models import apply_limit_choices_to_to_formfield
from django.shortcuts import get_object_or_404
from ninja import FilterSchema, Query, Schema, Status
from ninja.errors import ConfigError, HttpError, ValidationError
from ninja.orm import create_schema as model_schema
from ninja.orm.fields import get_schema_field

from .injection import Depends
from .routing import Router, paginate

NOT_FILTERABLE = (models.ManyToManyField, models.JSONField, models.BinaryField, models.FileField)

#: Where the fields are whose form fields depend on nothing else: others can read rows, or have code of their own.
STEADY = ("django.db.models.fields", "django.db.models.fields.json")


@lru_cache(maxsize=200)  # clients choose the names, among those of the model
def _form(model: type[Model], names: tuple[str, ...]) -> tuple[Any, list[Any]]:
    """The form of these fields, and those to make again each time."""
    form = modelform_factory(model, fields=[*names])
    fields = [model._meta.get_field(name) for name in form.base_fields]
    return form, [field for field in fields if type(field).__module__ not in STEADY]


def _save(model: type[Model], payload: Schema, instance: Model | None = None) -> Model:
    data = payload.dict(exclude_unset=True)
    for name, value in data.items():
        if isinstance(model._meta.get_field(name), models.JSONField) and value is not None:
            data[name] = json.dumps(value)  # forms expect the text
    kind, others = _form(model, (*data,))
    form = kind(data, instance=instance)
    for field in others:
        form.fields[field.name] = made = field.formfield()
        apply_limit_choices_to_to_formfield(made)
    if not form.is_valid():
        fields = type(payload).model_fields
        raise ValidationError(
            [
                {"type": error["code"] or "invalid", "loc": ["body", *loc], "msg": error["message"]}
                for name, errors in form.errors.get_json_data().items()
                for loc in [[fields[name].alias or name] if name in fields else []]
                for error in errors
            ]
        )
    with transaction.atomic():
        saved: Model = form.save()
    return saved


def _filters(model: type[Model], fields: Iterable[Any]) -> Any:
    names = [field.name for field in fields if not isinstance(field, NOT_FILTERABLE)]
    options: Any = {"optional_fields": "__all__", "base_class": FilterSchema}
    schema = model_schema(model, name=f"{model.__name__}Filter", fields=names, **options)
    for field in schema.model_fields.values():  # a filter is off until given, whatever the model's default
        field.default, field.default_factory = None, None
    schema.model_rebuild(force=True)
    return schema


def crud_router(
    model: type[Model],
    *,
    name: str,
    operations: str = "CRUD",
    exclude: Iterable[str] = (),
    queryset: QuerySet[Any] | Callable[..., QuerySet[Any]] | None = None,
    create_schema: type[Schema] | None = None,
    read_schema: type[Schema] | None = None,
    update_schema: type[Schema] | None = None,
    filter_schema: type[FilterSchema] | None = None,
) -> Router:
    fields = {field.name: field for field in (*model._meta.concrete_fields, *model._meta.many_to_many)}
    hidden = {*exclude}
    if unknown := hidden - {*fields}:
        raise ConfigError(f"{model.__name__} has no field {', '.join(sorted(unknown))} to exclude")
    given = [create_schema, read_schema, update_schema]
    if issubclass(model, AbstractBaseUser) and "password" not in hidden and None in given:
        raise ConfigError(f"{model.__name__} has a password: hide it with `exclude`, or give your own schemas")

    shown = [field for field in fields.values() if field.name not in hidden]
    writable = [field for field in shown if field.editable and not field.auto_created]
    editable = [field for field in writable if not isinstance(field, models.FileField)]
    if "C" in operations and not create_schema and any(not field.blank for field in {*writable} - {*editable}):
        raise ConfigError(f"{model.__name__} needs a file, JSON has none: leave C out of `operations`")
    optional = [field.name for field in editable if field.many_to_many and field.blank]

    def schema(suffix: str, of: Iterable[Any], **options: Any) -> Any:
        return model_schema(model, name=f"{model.__name__}{suffix}", fields=[field.name for field in of], **options)

    read = read_schema or schema("Read", shown)
    create = create_schema or schema("Create", editable, optional_fields=optional)
    update = update_schema or schema("Update", editable, optional_fields="__all__")
    readable = [field for field in fields.values() if field.name in read.model_fields]
    filters = filter_schema or _filters(model, readable)
    # `author: AuthorSchema` reads the author, `author_id` does not
    related = [
        field.name
        for field in readable
        if field.many_to_many or (field.is_relation and read.model_fields[field.name].alias is None)
    ]
    key = get_schema_field(model._meta.pk)[0]
    if type(None) in getattr(key, "__args__", ()):  # a new object has no key yet, a path does
        key = next(kind for kind in key.__args__ if kind is not type(None))

    def everything() -> QuerySet[Any]:
        return model._default_manager.all() if queryset is None or callable(queryset) else queryset.all()

    source = Depends(queryset if callable(queryset) else everything)

    def create_view(payload: Any) -> Any:
        return _save(model, payload)

    def list_view(filters: Any, rows: QuerySet[Any] = source) -> Any:
        found = filters.filter(rows).prefetch_related(*related)
        return found if found.ordered else found.order_by("pk")

    def get_view(id: Any, rows: QuerySet[Any] = source) -> Any:
        return get_object_or_404(rows, pk=id)

    def update_view(id: Any, payload: Any, rows: QuerySet[Any] = source) -> Any:
        return _save(model, payload, get_object_or_404(rows, pk=id))

    def delete_view(id: Any, rows: QuerySet[Any] = source) -> Any:
        try:
            get_object_or_404(rows, pk=id).delete()
        except (models.ProtectedError, models.RestrictedError) as error:
            raise HttpError(409, str(error.args[0])) from error
        return Status(204, None)

    # the types are only known now
    create_view.__annotations__["payload"] = create
    in_query: Any = Query
    list_view.__annotations__["filters"] = in_query[filters]
    update_view.__annotations__["payload"] = update
    by_id: list[Callable[..., Any]] = [get_view, update_view, delete_view]
    for view in by_id:
        view.__annotations__["id"] = key

    many: Any = list.__class_getitem__(read)

    router = Router()
    for operation, action, method, path, view, response in (
        ("C", "create", "POST", "/", create_view, {201: read}),
        ("R", "list", "GET", "/", paginate(list_view), many),
        ("R", "get", "GET", "/{id}", get_view, read),
        ("U", "update", "PATCH", "/{id}", update_view, read),
        ("D", "delete", "DELETE", "/{id}", delete_view, {204: None}),
    ):
        if operation in operations:
            router.add_api_operation(
                path,
                [method],
                view,
                response=response,
                summary=f"{action.title()} {model._meta.verbose_name}",
                operation_id=f"{action}_{name}",
                by_alias=True,  # `author_id`, as in what is sent
                url_name=f"{action}_{name}",
            )
    return router
