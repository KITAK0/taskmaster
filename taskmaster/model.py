"""Typed configuration model for Taskmaster.

The dataclasses in this module are deliberately plain data: parsing and
validation live in ``taskmaster.config``, and runtime state will live elsewhere.
All paths stored here are absolute and normalized.
"""

from __future__ import annotations

import signal
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType


class Autorestart(StrEnum):
    """When a program should be restarted after it exits on its own."""

    ALWAYS = "always"
    NEVER = "never"
    UNEXPECTED = "unexpected"


@dataclass(frozen=True, slots=True)
class DaemonConfig:
    """Daemon-level paths, already resolved to absolute paths."""

    logfile: Path
    pidfile: Path
    socket: Path


@dataclass(frozen=True, slots=True)
class ProgramConfig:
    """Validated configuration for one supervised program and all its instances."""

    name: str
    cmd: str
    numprocs: int = 1
    autostart: bool = True
    autorestart: Autorestart = Autorestart.UNEXPECTED
    exitcodes: tuple[int, ...] = (0,)
    startretries: int = 3
    starttime: float = 1.0
    stopsignal: int = signal.SIGTERM
    stoptime: float = 10.0
    stdout: Path | None = None
    stderr: Path | None = None
    env: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    workingdir: Path = field(default_factory=lambda: Path.cwd().resolve())
    umask: int = 0o022

    @property
    def stopsignal_name(self) -> str:
        """Canonical signal name, for example ``SIGTERM``."""
        return signal.Signals(self.stopsignal).name


@dataclass(frozen=True, slots=True)
class TaskmasterConfig:
    """A complete validated configuration, including the file it came from."""

    source: Path
    daemon: DaemonConfig
    programs: Mapping[str, ProgramConfig] = field(default_factory=lambda: MappingProxyType({}))
