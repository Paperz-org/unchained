"""Templates compiled once, as Django does unless it is told how to load them. nanodjango tells it."""

from typing import Any

from django.conf import settings
from django.template.loaders import base, cached


class Loader(cached.Loader):
    """Django's, but not with `DEBUG`: a template that is edited is seen at once. `serve` turns it off late."""

    def get_template(self, template_name: str, skip: Any = None) -> Any:
        if settings.DEBUG:
            return base.Loader.get_template(self, template_name, skip)
        return super().get_template(template_name, skip)
