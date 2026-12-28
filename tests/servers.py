"""Run commands and servers like a user would."""

import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import count
from pathlib import Path
from textwrap import dedent
from typing import Any

import httpx

BIN = Path(sys.executable).parent
#: Seconds until something counts as stuck, not slow: a busy machine takes ten times longer than an idle one.
STUCK = 90
UNCHAINED = str(BIN / "unchained")


def environment(**extra: str) -> dict[str, str]:
    return {
        "PATH": f"{BIN}:/usr/bin:/bin",
        "HOME": os.environ.get("HOME", "/"),
        **{name: value for name, value in os.environ.items() if name.startswith(("COVERAGE_", "UNCHAINED_PATCHES"))},
        "DJANGO_SECRET_KEY": "for the tests",
        "DJANGO_SUPERUSER_PASSWORD": "for the tests",
        **extra,
    }


def run(*command: str, cwd: Path, stuck: float | None = STUCK, **extra: str) -> subprocess.CompletedProcess[str]:
    env = environment(PYTHONFAULTHANDLER="1", **extra)
    with subprocess.Popen(
        command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    ) as process:
        try:
            output, errors = process.communicate(timeout=stuck)
        except subprocess.TimeoutExpired as error:
            process.send_signal(signal.SIGABRT)  # Python then says where each thread is
            error.add_note("\n".join(process.communicate()))
            raise
    return subprocess.CompletedProcess(command, process.returncode, output, errors)


def ok(*command: str, cwd: Path, stuck: float | None = STUCK, **extra: str) -> str:
    done = run(*command, cwd=cwd, stuck=stuck, **extra)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout + done.stderr


def write(folder: Path, source: str, name: str = "main.py") -> Path:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dedent(source))
    return folder


def probe(folder: Path, code: str, **env: str) -> Any:
    """What `code` leaves in `result`, run next to main.py."""
    return json.loads(
        ok("python", "-c", f"{dedent(code)}\nimport json; print(json.dumps(result))", cwd=folder, stuck=STUCK, **env)
    )


# a range for each process, below the ports the system hands out: tests that run at once do not share any
_ports = count(10_000 + 100 * (os.getpid() % 220))


def free_port() -> int:
    for port in _ports:
        with socket.socket() as probed:
            if probed.connect_ex(("127.0.0.1", port)):
                return port
    raise AssertionError("no free port")


@contextmanager
def serving(*command: str, cwd: Path, **extra: str) -> Iterator[httpx.Client]:
    """The server started by `command`, where HOST and PORT are filled in."""
    port = str(free_port())
    log = cwd / f"server-{port}.log"
    with log.open("w") as output:
        server = subprocess.Popen(
            [part.replace("PORT", port) for part in command],
            cwd=cwd,
            env=environment(**extra),
            stdout=output,
            stderr=output,
            start_new_session=True,
        )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=STUCK) as client:
            deadline = time.monotonic() + STUCK
            while True:
                try:
                    # short attempts: macOS tries one again after up to 32 seconds, when nothing listens yet
                    client.get("/", timeout=httpx.Timeout(STUCK, connect=1))
                    break
                except httpx.TransportError:
                    assert server.poll() is None and time.monotonic() < deadline, log.read_text()
                    time.sleep(0.1)
            try:
                yield client
            except AssertionError as error:
                error.add_note(log.read_text()[-4000:])
                raise
    finally:
        # the whole group: development servers have a child that reloads
        if server.poll() is None:
            os.killpg(server.pid, 15)
        server.wait(STUCK)
