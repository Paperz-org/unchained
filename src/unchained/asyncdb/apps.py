from django.apps import AppConfig


class AsyncDB(AppConfig):
    name = __package__ or ""
    label = "asyncdb"

    def ready(self) -> None:
        from .scopes import install

        install()
