"""`app.admin`: a decorator for your models, and `register` for the others."""

from collections.abc import Callable, Iterable
from typing import Any, TypeVar, overload

from django.contrib import admin
from django.contrib.admin import ModelAdmin
from django.db.models import Model

M = TypeVar("M", bound=type[Model])


class UnchainedAdmin:
    @overload
    def __call__(self, model: M) -> M: ...
    @overload
    def __call__(self, model: None = None, **options: Any) -> Callable[[M], M]: ...
    def __call__(self, model: Any = None, **options: Any) -> Any:
        """`@app.admin` or `@app.admin(list_display=[...])`, on a model."""

        def register(model: M) -> M:
            self.register(model, **options)
            return model

        return register if model is None else register(model)

    def register(
        self,
        model_or_iterable: type[Model] | Iterable[type[Model]],
        admin_class: "type[ModelAdmin[Any]] | None" = None,
        **options: Any,
    ) -> None:
        """Show models in the admin."""
        admin.site.register(model_or_iterable, admin_class, **options)

    def unregister(self, model_or_iterable: type[Model] | Iterable[type[Model]]) -> None:
        """Remove models from the admin, such as one an app has registered."""
        admin.site.unregister(model_or_iterable)

    def get_urls(self) -> list[Any]:
        return admin.site.get_urls()
