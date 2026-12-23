"""OS process backend: spawn, poll, and signal supervised child processes.

This module is the only place that talks to ``subprocess``, ``os.killpg``, and
child process groups.  The supervision policy (Phase 3) only sees the small
:class:`ProcessBackend` / :class:`ProcessHandle` interfaces, so it can be
tested with an in-memory fake instead of real processes.

Why the pieces look like this:

* Commands run through ``/bin/sh -c`` so shell syntax in ``cmd`` works.
* Every child gets ``start_new_session=True``, which makes it a session and
  process-group leader (``pid == pgid == sid``).  Signals are sent with
  ``os.killpg`` so shell children and grandchildren are reached too.
* stdin is ``/dev/null``; stdout/stderr go to ``/dev/null`` or append-only
  files.  No pipes are used, so a chatty child can never block on a full pipe.
* Output files are opened by the parent just for the spawn call and closed
  again by the parent right afterwards (``ExitStack``); the child keeps its
  own inherited descriptor.
* ``Popen.poll()`` is the only way children are reaped.  Never also call
  ``os.waitpid(-1, ...)``: it would steal ``Popen``'s children and make
  ``Popen.poll()`` raise ``ChildProcessError``.
* Stopping never sleeps: :class:`ManagedProcess` records a deadline and the
  event loop calls :meth:`ManagedProcess.enforce_stop` on each tick.

See ``docs/phase-2-process-lifecycle.md`` for the longer explanation.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Protocol

from taskmaster.model import ProgramConfig

_SHELL = "/bin/sh"


class ProcessError(RuntimeError):
    """Base class for process backend errors."""


class ProcessSpawnError(ProcessError):
    """A child process could not be started (bad cwd, output path, missing shell)."""


class ProcessHandle(Protocol):
    """Read-only identity of a spawned process, independent of the backend."""

    @property
    def instance_name(self) -> str:
        """Name of this instance, for example ``web_00``."""

    @property
    def pid(self) -> int:
        """Process id of the child (and of its process group/session leader)."""

    @property
    def started_at(self) -> float:
        """Monotonic timestamp recorded when the spawn finished."""


@dataclass(slots=True)
class SubprocessHandle:
    """Concrete handle returned by :class:`SubprocessBackend`."""

    instance_name: str
    pid: int
    started_at: float
    popen: subprocess.Popen[bytes]


class ProcessBackend(Protocol):
    """The OS operations a supervisor needs from the process layer."""

    def spawn(self, program: ProgramConfig, instance_name: str) -> ProcessHandle:
        """Start one instance of *program* and return its handle."""

    def poll(self, handle: ProcessHandle) -> int | None:
        """Return the exit status, or None while the process is still alive."""

    def signal_group(self, handle: ProcessHandle, sig: int) -> bool:
        """Send *sig* to the process group; False if the group is already gone."""


class SubprocessBackend:
    """Real process backend built on ``subprocess.Popen`` and ``os.killpg``."""

    def __init__(
        self,
        *,
        base_env: Mapping[str, str] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create a backend.

        ``base_env`` is the environment children inherit before ``program.env``
        overrides it.  When omitted, ``os.environ`` is used at spawn time.
        ``monotonic`` is injectable so tests can control ``started_at``.
        """
        self._base_env = dict(base_env) if base_env is not None else None
        self._monotonic = monotonic

    def spawn(self, program: ProgramConfig, instance_name: str) -> SubprocessHandle:
        """Launch ``/bin/sh -c program.cmd`` in a new session/process group.

        Raises :class:`ProcessSpawnError` if the OS refuses to start the child
        or if an output file cannot be opened.  A command that does not exist
        is *not* a spawn error: the shell starts and then exits with code 127.
        """
        env = self._build_env(program)
        try:
            with ExitStack() as stack:
                stdout = self._open_output(program.stdout, stack)
                stderr = self._open_output(program.stderr, stack)
                popen = subprocess.Popen(
                    [_SHELL, "-c", program.cmd],
                    stdin=subprocess.DEVNULL,
                    stdout=stdout,
                    stderr=stderr,
                    cwd=program.workingdir,
                    env=env,
                    umask=program.umask,
                    start_new_session=True,
                    close_fds=True,
                )
        except OSError as exc:
            reason = exc.strerror or str(exc)
            raise ProcessSpawnError(
                f"{instance_name}: failed to start {program.cmd!r}: {reason}"
            ) from exc

        started_at = self._monotonic()
        return SubprocessHandle(
            instance_name=instance_name,
            pid=popen.pid,
            started_at=started_at,
            popen=popen,
        )

    def poll(self, handle: ProcessHandle) -> int | None:
        """Return the exit status via ``Popen.poll()``, reaping if it has exited.

        The return value is the exit code (0-255), or a *negative* signal
        number when the child was killed by a signal (``-15`` for SIGTERM).
        Repeated calls after exit keep returning the same value.  ``Popen``
        caches it, so the child is reaped only once.
        """
        return self._unwrap(handle).popen.poll()

    def signal_group(self, handle: ProcessHandle, sig: int) -> bool:
        """Send *sig* to the handle's process group using ``os.killpg``.

        Returns True if the signal was delivered to the group.  Returns False
        (without signalling) when the child has already been reaped, or when
        the group no longer exists (``ProcessLookupError``).  Never signalling
        a reaped pid is deliberate: its pid, and therefore its process-group
        id, could already have been reused by an unrelated process.
        """
        unwrapped = self._unwrap(handle)
        if unwrapped.popen.returncode is not None:
            return False
        try:
            os.killpg(unwrapped.pid, sig)
        except ProcessLookupError:
            return False
        return True

    def _build_env(self, program: ProgramConfig) -> dict[str, str]:
        """Merge the base environment with the program's ``env`` overrides."""
        base = self._base_env if self._base_env is not None else os.environ
        return {**base, **program.env}

    @staticmethod
    def _open_output(path: Path | None, stack: ExitStack) -> int | IO[bytes]:
        """Return the stdout/stderr target for ``Popen``.

        ``None`` (config value ``NONE``) maps to ``/dev/null``.  Otherwise the
        parent directories are created and the file is opened in append mode;
        its parent-side handle is registered on *stack* so it is closed as soon
        as ``Popen`` has duplicated it into the child.
        """
        if path is None:
            return subprocess.DEVNULL
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("ab")
        stack.callback(handle.close)
        return handle

    @staticmethod
    def _unwrap(handle: ProcessHandle) -> SubprocessHandle:
        """Type-check a handle and return the concrete ``SubprocessHandle``."""
        if not isinstance(handle, SubprocessHandle):
            raise TypeError("SubprocessBackend can only use handles returned by its own spawn()")
        return handle


class ManagedProcess:
    """One spawned child plus its non-blocking graceful-stop timer.

    ``request_stop(now)`` sends the configured ``stopsignal`` once and records
    ``deadline = now + stoptime``.  ``enforce_stop(now)`` sends SIGKILL to the
    process group once ``now >= deadline``.  Neither method sleeps or waits, so
    a stubborn program cannot freeze the event loop or starve other programs.

    Callers drive the object like this on every event-loop tick::

        code = managed.poll()
        managed.enforce_stop(monotonic_now)
    """

    def __init__(
        self,
        backend: ProcessBackend,
        program: ProgramConfig,
        handle: ProcessHandle,
    ) -> None:
        self._backend = backend
        self._program = program
        self._handle = handle
        self._stop_deadline: float | None = None
        self._kill_attempted = False

    @classmethod
    def start(
        cls,
        backend: ProcessBackend,
        program: ProgramConfig,
        instance_name: str,
    ) -> ManagedProcess:
        """Spawn an instance through *backend* and wrap its handle."""
        handle = backend.spawn(program, instance_name)
        return cls(backend, program, handle)

    @property
    def handle(self) -> ProcessHandle:
        """The backend-specific handle (see :class:`ProcessHandle`)."""
        return self._handle

    @property
    def instance_name(self) -> str:
        """Instance name, for example ``web_00``."""
        return self._handle.instance_name

    @property
    def pid(self) -> int:
        """Child process id."""
        return self._handle.pid

    @property
    def started_at(self) -> float:
        """Monotonic timestamp recorded by the backend when spawning finished."""
        return self._handle.started_at

    @property
    def stop_deadline(self) -> float | None:
        """Monotonic time at which SIGKILL becomes due, or None if not stopping."""
        return self._stop_deadline

    @property
    def kill_attempted(self) -> bool:
        """Whether the SIGKILL escalation has already been triggered."""
        return self._kill_attempted

    def poll(self) -> int | None:
        """Return the exit status, or None while the child is still running."""
        return self._backend.poll(self._handle)

    def request_stop(self, now: float) -> bool:
        """Ask the process group to stop and start the grace timer.

        *now* is monotonic seconds, on the same clock as ``started_at``.
        Returns True if this call sent the stop signal.  Calling it again while
        a stop is already in progress is a no-op and returns False.  If the
        process already exited, the backend does not signal and False is
        returned, but the grace deadline is still recorded.
        """
        if self._stop_deadline is not None:
            return False
        sent = self._backend.signal_group(self._handle, self._program.stopsignal)
        self._stop_deadline = now + self._program.stoptime
        return sent

    def enforce_stop(self, now: float) -> bool:
        """Escalate to SIGKILL on the process group once the deadline is due.

        Call this on every tick after :meth:`request_stop`.  Returns True only
        on the call that actually delivers SIGKILL; repeated calls and calls
        before ``stop_deadline`` return False.  When ``stoptime`` is 0 the
        deadline equals the time passed to :meth:`request_stop`, so calling
        ``enforce_stop(now)`` immediately sends SIGKILL.
        """
        if self._stop_deadline is None or self._kill_attempted:
            return False
        if now < self._stop_deadline:
            return False
        self._kill_attempted = True
        return self._backend.signal_group(self._handle, signal.SIGKILL)
