"""In-memory process fakes for fast, deterministic unit tests.

``FakeBackend`` implements the same methods as ``SubprocessBackend`` but
records signals and lets tests decide when a child "exits".  No OS process is
ever spawned, so state and timer logic can be tested in microseconds.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from taskmaster.model import ProgramConfig


@dataclass(slots=True)
class FakeHandle:
    """The fake counterpart of ``SubprocessHandle``."""

    instance_name: str
    pid: int
    started_at: float
    exit_code: int | None = None
    signals: list[int] = field(default_factory=list)


class FakeBackend:
    """In-memory implementation of the ``ProcessBackend`` interface."""

    def __init__(self, *, started_at: float = 0.0, first_pid: int = 1000) -> None:
        self.started_at = started_at
        self._next_pid = first_pid
        self.spawned: list[tuple[ProgramConfig, str, FakeHandle]] = []
        self.signal_log: list[tuple[str, int]] = []

    def spawn(self, program: ProgramConfig, instance_name: str) -> FakeHandle:
        handle = FakeHandle(
            instance_name=instance_name,
            pid=self._next_pid,
            started_at=self.started_at,
        )
        self._next_pid += 1
        self.spawned.append((program, instance_name, handle))
        return handle

    def poll(self, handle: FakeHandle) -> int | None:
        return handle.exit_code

    def signal_group(self, handle: FakeHandle, sig: int) -> bool:
        if handle.exit_code is not None:
            return False
        handle.signals.append(sig)
        self.signal_log.append((handle.instance_name, sig))
        return True
