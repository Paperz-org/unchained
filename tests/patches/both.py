"""The same requests, given to Django's own handler and to that of unchained."""

from pathlib import Path
from textwrap import dedent
from typing import Any

from ..servers import UNCHAINED, ok, probe, write

ASK = """
import asyncio, contextvars, json, logging, os, sys, threading, weakref
logging.disable(logging.CRITICAL)
import main
main.app._pre_xsgi()
from asgiref.sync import sync_to_async
from django.core.handlers.asgi import ASGIHandler
from django.db.backends.signals import connection_created
from unchained._patches.django.handler import Handler

connected = weakref.WeakSet()
made = []

def _connected(connection, **_):
    connected.add(connection)
    made.append(1)

connection_created.connect(_connected, weak=False)

def open_connections():
    "One that is closed within a transaction keeps its object until the end of the transaction."
    return sum(one.connection is not None and not one.closed_in_transaction for one in [*connected])

async def ask(handler, path, leave=None, sending=None):
    "One request, in the task of the caller. The client leaves when `leave` is set."
    sent, asked, finished = [], [], asyncio.Event()

    async def receive():
        asked.append(1)
        if len(asked) > 1:
            await (leave or finished).wait()
            return {"type": "http.disconnect"}
        return {"type": "http.request", "body": b""}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            finished.set()
            if sending:
                sending()

    path, _, query = path.partition("?")
    scope = {
        "type": "http", "method": "GET", "path": path, "raw_path": path.encode(), "query_string": query.encode(),
        "headers": [(b"host", b"localhost")], "http_version": "1.1", "scheme": "http",
    }
    try:
        await handler(scope, receive, send)
    except Exception as error:
        return [type(error).__name__]
    if not sent:
        return ["left"]
    body = b"".join(message.get("body", b"") for message in sent[1:]).decode()
    return [sent[0]["status"], body if sent[0]["status"] < 400 else ""]

def alone(handler, path, **options):
    "As a server: a task and a context for each request."
    return asyncio.create_task(ask(handler, path, **options), context=contextvars.Context())
"""

EACH = """
async def alone_with(kind):
    connected.clear()  # what Django left open is not ours
    return await everything(kind())

result = [asyncio.run(alone_with(kind)) for kind in (ASGIHandler, Handler)]
"""


def site(folder: Path, source: str) -> Path:
    write(folder, source)
    ok(UNCHAINED, "manage", "migrate", cwd=folder)
    return folder


def both(folder: Path, everything: str, **env: str) -> Any:
    """What `async def everything(handler)` gives for each: Django's, then ours."""
    script = f"{ASK}\n{dedent(everything)}\n{EACH}"
    return probe(folder, script, PYTHONWARNINGS="ignore", **env)
