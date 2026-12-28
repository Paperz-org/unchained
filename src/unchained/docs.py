"""ninja's documentation page, with a dark mode."""

from pathlib import Path

from ninja.openapi.docs import Swagger

TEMPLATE = str(Path(__file__).parent / "templates" / "swagger.html")


class UnchainedSwagger(Swagger):
    template = TEMPLATE
    template_cdn = TEMPLATE
