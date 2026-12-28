"""
Django's ORM on async drivers, without threads.

`await Book.objects.aget()` runs Django's own sync code in a greenlet, as SQLAlchemy does: when it reaches
the database, the greenlet steps aside and the event loop waits for the async driver. The greenlets, the
drivers and the pool are SQLAlchemy's; which connection a task uses, and Django's transactions, are here.
This package knows nothing of unchained, on purpose: it is meant to become a project of its own.

    INSTALLED_APPS = [..., "unchained.asyncdb"]
    DATABASES = {"default": {"ENGINE": "unchained.asyncdb.postgresql", ...}}

Databases with another engine keep Django's threads, with the same interface.
"""

from .scopes import run_sync
from .transaction import atomic

__all__ = ["atomic", "run_sync"]
