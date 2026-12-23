"""Shared helpers for integration tests.

The helpers keep tests fast and deterministic: polling with a timeout instead
of fixed ``time.sleep`` assertions, driving a ``ManagedProcess`` like an event
loop would, and checking Linux ``/proc`` state for grandchildren.
"""

from __future__ import annotations

import shlex
import signal
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from taskmaster.model import ProgramConfig
from taskmaster.process import ManagedProcess, ProcessBackend

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def python_cmd(code: str, *, exec_replace: bool = False) -> str:
    """Build a shell command that runs *code* with the test interpreter.

    ``exec_replace=True`` prefixes ``exec`` so ``/bin/sh`` replaces itself with
    Python.  That guarantees the child pid is the Python process itself (and
    that signals sent to it are not handled by an extra shell process).
    """
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
    if exec_replace:
        return f"exec {command}"
    return command


def fixture_cmd(script: str, *args: object) -> str:
    """Build a shell command that execs a helper script from tests/fixtures."""
    parts = [
        "exec",
        shlex.quote(sys.executable),
        shlex.quote(str(FIXTURES_DIR / script)),
        *(shlex.quote(str(arg)) for arg in args),
    ]
    return " ".join(parts)


def wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 5.0,
    interval: float = 0.01,
    message: str = "condition was not met",
) -> None:
    """Poll *predicate* until it is true, or fail the test after *timeout*."""
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s: {message}")
        time.sleep(interval)


def wait_for_file_text(path: Path, expected: str, *, timeout: float = 5.0) -> str:
    """Wait until *path* contains *expected*, then return its full contents."""
    contents = ""

    def ready() -> bool:
        nonlocal contents
        try:
            contents = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return False
        return expected in contents

    wait_until(
        ready,
        timeout=timeout,
        message=f"{path} never contained {expected!r}",
    )
    return contents


def drive_until_exit(
    managed: ManagedProcess,
    *,
    now: Callable[[], float] = time.monotonic,
    timeout: float = 5.0,
    interval: float = 0.01,
) -> int:
    """Act like an event loop: poll and enforce stop deadlines until exit.

    Returns the exit status.  Raises ``AssertionError`` if the process is still
    running after *timeout*, so a hang fails the test instead of blocking CI.
    """
    wall_deadline = time.monotonic() + timeout
    while True:
        code = managed.poll()
        if code is not None:
            return code
        managed.enforce_stop(now())
        if time.monotonic() >= wall_deadline:
            raise AssertionError(
                f"{managed.instance_name} (pid {managed.pid}) did not exit within {timeout}s"
            )
        time.sleep(interval)


def pid_is_alive(pid: int) -> bool:
    """Return True if Linux *pid* exists and is not a zombie.

    Only used in integration tests on the Linux VM.  Reading ``/proc/<pid>/stat``
    avoids counting a zombie (which ``os.kill(pid, 0)`` would still accept) as
    alive.  The process name in parentheses may contain spaces or ``)``, so the
    state field is taken after the last ``)``.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return False
    state = stat.rsplit(")", 1)[1].split()[0]
    return state != "Z"


@contextmanager
def running_process(
    backend: ProcessBackend,
    program: ProgramConfig,
    instance_name: str = "test_00",
) -> Iterator[ManagedProcess]:
    """Spawn a process and guarantee cleanup even when an assertion fails.

    Cleanup sends SIGKILL to the group and reaps the child, preventing leaked
    test processes from confusing later tests.
    """
    managed = ManagedProcess.start(backend, program, instance_name)
    try:
        yield managed
    finally:
        if managed.poll() is None:
            backend.signal_group(managed.handle, signal.SIGKILL)
            try:
                drive_until_exit(managed, timeout=2.0)
            except AssertionError:
                pass
