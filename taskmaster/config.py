"""YAML loading, validation, and normalization for Taskmaster configuration files.

Public entry points:

``load_config(path)``
    Read and parse a YAML file, then validate it.
``parse_config(data, base_dir=..., source=...)``
    Validate an already-parsed mapping (handy in tests).

Every validation failure raises :class:`ConfigError` with a dotted location such
as ``programs.web.starttime`` so the message can be shown directly to the user.
"""

from __future__ import annotations

import math
import os
import re
import signal
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml

from taskmaster.model import (
    Autorestart,
    DaemonConfig,
    ProgramConfig,
    TaskmasterConfig,
)

TOP_LEVEL_KEYS = frozenset({"daemon", "programs"})
DAEMON_KEYS = frozenset({"logfile", "pidfile", "socket"})
PROGRAM_KEYS = frozenset(
    {
        "cmd",
        "numprocs",
        "autostart",
        "autorestart",
        "exitcodes",
        "startretries",
        "starttime",
        "stopsignal",
        "stoptime",
        "stdout",
        "stderr",
        "env",
        "workingdir",
        "umask",
    }
)

# Program names double as CLI tokens and as the prefix of instance names
# ("web_00"); spaces, dots, slashes and colons would make those ambiguous.
_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")


class ConfigError(ValueError):
    """Raised when a configuration file cannot be read, parsed, or validated."""


def load_config(path: str | os.PathLike[str]) -> TaskmasterConfig:
    """Read *path* and return a validated :class:`TaskmasterConfig`."""
    config_path = Path(path).expanduser().resolve()
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        reason = exc.strerror or str(exc)
        raise ConfigError(f"{config_path}: cannot read configuration file: {reason}") from exc
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{config_path}: configuration file is not valid UTF-8: {exc}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{config_path}: invalid YAML: {exc}") from exc
    return parse_config(data, base_dir=config_path.parent, source=config_path)


def parse_config(
    data: object,
    *,
    base_dir: Path | str,
    source: Path | str = "<config>",
) -> TaskmasterConfig:
    """Validate *data* (the result of ``yaml.safe_load``) and build a config."""
    base_path = Path(base_dir).resolve()
    root = _require_mapping(data, "config")
    _check_unknown_keys(root, TOP_LEVEL_KEYS, "config")

    daemon = _parse_daemon(root.get("daemon"), base_path)

    if "programs" not in root:
        raise ConfigError("programs: missing required mapping")
    programs = _parse_programs(root["programs"], base_path)

    return TaskmasterConfig(
        source=Path(source),
        daemon=daemon,
        programs=programs,
    )


# ---------------------------------------------------------------------------
# Generic validation helpers
# ---------------------------------------------------------------------------


def _require_mapping(value: object, location: str) -> Mapping[Any, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{location}: expected a mapping, got {type(value).__name__}")
    return value


def _check_unknown_keys(mapping: Mapping[Any, Any], allowed: frozenset[str], location: str) -> None:
    unknown = [key for key in mapping if key not in allowed]
    if unknown:
        names = ", ".join(repr(key) for key in unknown)
        raise ConfigError(f"{location}: unknown option(s): {names}")


def _require_non_empty_str(value: object, location: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{location}: must be a non-empty string, got {value!r}")
    return value


def _require_bool(value: object, location: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{location}: must be true or false, got {value!r}")
    return value


def _require_int(
    value: object,
    location: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    # bool is a subclass of int in Python, so reject it explicitly.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{location}: must be an integer, got {value!r}")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{location}: must be >= {minimum}, got {value!r}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{location}: must be <= {maximum}, got {value!r}")
    return value


def _require_number(value: object, location: str, *, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{location}: must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ConfigError(f"{location}: must be finite, got {value!r}")
    if minimum is not None and number < minimum:
        raise ConfigError(f"{location}: must be >= {minimum:g}, got {value!r}")
    return number


def _resolve_path(value: object, base_dir: Path, location: str) -> Path:
    """Require a path string and resolve it from *base_dir* to an absolute path."""
    text = _require_non_empty_str(value, location).strip()
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()


# ---------------------------------------------------------------------------
# Daemon section
# ---------------------------------------------------------------------------


def _runtime_dir() -> Path | None:
    """Return ``$XDG_RUNTIME_DIR`` if set to an absolute path, else ``None``."""
    raw = os.environ.get("XDG_RUNTIME_DIR")
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        return None
    return path


def _default_pidfile() -> Path:
    runtime = _runtime_dir()
    if runtime is not None:
        return runtime / "taskmaster.pid"
    return Path("/tmp") / f"taskmaster-{os.getuid()}.pid"


def _default_socket() -> Path:
    runtime = _runtime_dir()
    if runtime is not None:
        return runtime / "taskmaster.sock"
    return Path("/tmp") / f"taskmaster-{os.getuid()}.sock"


def _parse_daemon(value: object, base_dir: Path) -> DaemonConfig:
    raw: Mapping[Any, Any]
    if value is None:
        raw = {}
    else:
        raw = _require_mapping(value, "daemon")
    _check_unknown_keys(raw, DAEMON_KEYS, "daemon")

    if "logfile" in raw:
        logfile = _resolve_path(raw["logfile"], base_dir, "daemon.logfile")
    else:
        logfile = (base_dir / "taskmaster.log").resolve()

    if "pidfile" in raw:
        pidfile = _resolve_path(raw["pidfile"], base_dir, "daemon.pidfile")
    else:
        pidfile = _default_pidfile()

    if "socket" in raw:
        socket_path = _resolve_path(raw["socket"], base_dir, "daemon.socket")
    else:
        socket_path = _default_socket()

    return DaemonConfig(logfile=logfile, pidfile=pidfile, socket=socket_path)


# ---------------------------------------------------------------------------
# Program sections
# ---------------------------------------------------------------------------


def _parse_programs(value: object, base_dir: Path) -> Mapping[str, ProgramConfig]:
    raw_programs = _require_mapping(value, "programs")
    programs: dict[str, ProgramConfig] = {}
    for name, raw_program in raw_programs.items():
        programs[name] = _parse_program(name, raw_program, base_dir)
    return MappingProxyType(programs)


def _parse_program(name: object, raw: object, base_dir: Path) -> ProgramConfig:
    if not isinstance(name, str):
        raise ConfigError(f"programs: program names must be strings, got {name!r}")
    if not _NAME_RE.fullmatch(name):
        raise ConfigError(
            f"programs.{name}: invalid program name; use letters, digits, '_' or '-' "
            "(and do not start with '-')"
        )

    location = f"programs.{name}"
    data = _require_mapping(raw, location)
    _check_unknown_keys(data, PROGRAM_KEYS, location)

    if "cmd" not in data:
        raise ConfigError(f"{location}.cmd: missing required option")
    cmd = _require_non_empty_str(data["cmd"], f"{location}.cmd").strip()

    numprocs = 1
    if "numprocs" in data:
        numprocs = _require_int(data["numprocs"], f"{location}.numprocs", minimum=1)

    autostart = True
    if "autostart" in data:
        autostart = _require_bool(data["autostart"], f"{location}.autostart")

    autorestart = Autorestart.UNEXPECTED
    if "autorestart" in data:
        autorestart = _parse_autorestart(data["autorestart"], f"{location}.autorestart")

    exitcodes: tuple[int, ...] = (0,)
    if "exitcodes" in data:
        exitcodes = _parse_exitcodes(data["exitcodes"], f"{location}.exitcodes")

    startretries = 3
    if "startretries" in data:
        startretries = _require_int(data["startretries"], f"{location}.startretries", minimum=0)

    starttime = 1.0
    if "starttime" in data:
        starttime = _require_number(data["starttime"], f"{location}.starttime", minimum=0.0)

    stopsignal = int(signal.SIGTERM)
    if "stopsignal" in data:
        stopsignal = _parse_stopsignal(data["stopsignal"], f"{location}.stopsignal")

    stoptime = 10.0
    if "stoptime" in data:
        stoptime = _require_number(data["stoptime"], f"{location}.stoptime", minimum=0.0)

    stdout: Path | None = None
    if "stdout" in data:
        stdout = _parse_output(data["stdout"], f"{location}.stdout", base_dir)

    stderr: Path | None = None
    if "stderr" in data:
        stderr = _parse_output(data["stderr"], f"{location}.stderr", base_dir)

    env: Mapping[str, str] = MappingProxyType({})
    if "env" in data:
        env = _parse_env(data["env"], f"{location}.env")

    workingdir = Path.cwd().resolve()
    if "workingdir" in data:
        workingdir = _resolve_path(data["workingdir"], base_dir, f"{location}.workingdir")

    umask = 0o022
    if "umask" in data:
        umask = _parse_umask(data["umask"], f"{location}.umask")

    return ProgramConfig(
        name=name,
        cmd=cmd,
        numprocs=numprocs,
        autostart=autostart,
        autorestart=autorestart,
        exitcodes=exitcodes,
        startretries=startretries,
        starttime=starttime,
        stopsignal=stopsignal,
        stoptime=stoptime,
        stdout=stdout,
        stderr=stderr,
        env=env,
        workingdir=workingdir,
        umask=umask,
    )


def _parse_autorestart(value: object, location: str) -> Autorestart:
    if not isinstance(value, str):
        raise ConfigError(f"{location}: must be one of always, never, unexpected; got {value!r}")
    try:
        return Autorestart(value)
    except ValueError:
        allowed = ", ".join(member.value for member in Autorestart)
        raise ConfigError(f"{location}: must be one of {allowed}; got {value!r}") from None


def _parse_exitcodes(value: object, location: str) -> tuple[int, ...]:
    if isinstance(value, bool) or not isinstance(value, int):
        if not isinstance(value, list | tuple):
            raise ConfigError(
                f"{location}: must be an integer or a list of integers, got {value!r}"
            )
        raw_codes = list(value)
        is_list = True
    else:
        raw_codes = [value]
        is_list = False

    codes: list[int] = []
    for index, raw_code in enumerate(raw_codes):
        item_location = f"{location}[{index}]" if is_list else location
        code = _require_int(raw_code, item_location)
        if not 0 <= code <= 255:
            raise ConfigError(f"{item_location}: must be between 0 and 255, got {code!r}")
        codes.append(code)
    return tuple(codes)


def _parse_stopsignal(value: object, location: str) -> int:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{location}: must be a signal name such as TERM, got {value!r}")
    name = value.strip().upper()
    if not name.startswith("SIG"):
        name = f"SIG{name}"
    try:
        return int(signal.Signals[name])
    except KeyError:
        raise ConfigError(
            f"{location}: unknown signal {value!r} (examples: TERM, HUP, USR1, KILL)"
        ) from None


def _parse_output(value: object, location: str, base_dir: Path) -> Path | None:
    """Parse ``stdout``/``stderr``: ``NONE`` means discard, anything else is a path."""
    text = _require_non_empty_str(value, location)
    if text.strip().upper() == "NONE":
        return None
    return _resolve_path(value, base_dir, location)


def _parse_env(value: object, location: str) -> Mapping[str, str]:
    if value is None:
        return MappingProxyType({})
    mapping = _require_mapping(value, location)
    result: dict[str, str] = {}
    for key, raw_value in mapping.items():
        if not isinstance(key, str) or not key:
            raise ConfigError(f"{location}: variable names must be non-empty strings, got {key!r}")
        if "=" in key or "\x00" in key:
            raise ConfigError(
                f"{location}: invalid variable name {key!r} (must not contain '=' or NUL)"
            )
        item_location = f"{location}.{key}"
        if raw_value is None:
            raise ConfigError(f"{item_location}: value must not be null")
        if not isinstance(raw_value, str | int | float | bool):
            raise ConfigError(
                f"{item_location}: value must be a scalar (string, number, or "
                f"boolean), got {type(raw_value).__name__}"
            )
        text_value = str(raw_value)
        if "\x00" in text_value:
            raise ConfigError(f"{item_location}: value must not contain NUL")
        result[key] = text_value
    return MappingProxyType(result)


def _parse_umask(value: object, location: str) -> int:
    """Accept a mask as an int or an octal string.

    PyYAML implements YAML 1.1, where ``umask: 022`` is already the integer 18
    (octal 022), while ``umask: 0o22`` and ``umask: '022'`` arrive as strings.
    Normalizing here means the rest of the program only ever sees an int.
    """
    error = ConfigError(f"{location}: must be an octal mask such as 022 or '0o22', got {value!r}")
    if isinstance(value, bool):
        raise error
    if isinstance(value, int):
        mask = value
    elif isinstance(value, str):
        text = value.strip().lower()
        if text.startswith("0o"):
            text = text[2:]
        if not text or any(char not in "01234567" for char in text):
            raise error
        mask = int(text, 8)
    else:
        raise error

    if not 0 <= mask <= 0o777:
        raise ConfigError(f"{location}: must be between 000 and 777 (octal), got {value!r}")
    return mask
