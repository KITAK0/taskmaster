import os
import signal
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from taskmaster.config import ConfigError, load_config, parse_config
from taskmaster.model import Autorestart


def make_program(**overrides):
    """Return a minimal valid raw config with the given program overrides."""
    program = {"cmd": "python3 -m http.server"}
    program.update(overrides)
    return {"programs": {"web": program}}


def parse(data, base_dir: Path):
    return parse_config(data, base_dir=base_dir, source=base_dir / "taskmaster.yml")


def write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "taskmaster.yml"
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Defaults and path resolution
# ---------------------------------------------------------------------------


def test_defaults_without_xdg_runtime_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    config = parse(make_program(), tmp_path)

    assert config.source == tmp_path / "taskmaster.yml"
    assert config.daemon.logfile == (tmp_path / "taskmaster.log").resolve()
    assert config.daemon.pidfile == Path("/tmp") / f"taskmaster-{os.getuid()}.pid"
    assert config.daemon.socket == Path("/tmp") / f"taskmaster-{os.getuid()}.sock"


def test_default_pidfile_and_socket_use_xdg_runtime_dir(tmp_path, monkeypatch):
    runtime = tmp_path / "run"
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    config = parse(make_program(), tmp_path)

    assert config.daemon.pidfile == runtime / "taskmaster.pid"
    assert config.daemon.socket == runtime / "taskmaster.sock"


def test_relative_xdg_runtime_dir_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", "relative/run")
    config = parse(make_program(), tmp_path)

    assert config.daemon.pidfile == Path("/tmp") / f"taskmaster-{os.getuid()}.pid"


def test_program_defaults(tmp_path, monkeypatch):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    config = parse(make_program(), tmp_path / "conf")
    program = config.programs["web"]

    assert program.name == "web"
    assert program.cmd == "python3 -m http.server"
    assert program.numprocs == 1
    assert program.autostart is True
    assert program.autorestart is Autorestart.UNEXPECTED
    assert program.exitcodes == (0,)
    assert program.startretries == 3
    assert program.starttime == 1.0
    assert program.stopsignal == signal.SIGTERM
    assert program.stopsignal_name == "SIGTERM"
    assert program.stoptime == 10.0
    assert program.stdout is None
    assert program.stderr is None
    assert program.env == {}
    assert program.workingdir == cwd.resolve()
    assert program.umask == 0o022


def test_load_full_yaml_config(tmp_path):
    path = write_config(
        tmp_path,
        """
daemon:
  logfile: logs/tm.log
  pidfile: run/tm.pid
  socket: run/tm.sock

programs:
  web:
    cmd: "  python3 -m http.server 8000  "
    numprocs: 2
    autostart: false
    autorestart: always
    exitcodes: [0, 2]
    startretries: 0
    starttime: 0.5
    stopsignal: USR1
    stoptime: 2
    stdout: logs/web.out
    stderr: NONE
    env:
      STARTED_BY: taskmaster
      ANSWER: 42
      DEBUG: true
      RATIO: 1.5
    workingdir: work
    umask: 077
""",
    )

    config = load_config(path)
    assert config.source == path.resolve()
    assert config.daemon.logfile == tmp_path / "logs" / "tm.log"
    assert config.daemon.pidfile == tmp_path / "run" / "tm.pid"
    assert config.daemon.socket == tmp_path / "run" / "tm.sock"

    program = config.programs["web"]
    assert program.cmd == "python3 -m http.server 8000"
    assert program.numprocs == 2
    assert program.autostart is False
    assert program.autorestart is Autorestart.ALWAYS
    assert program.exitcodes == (0, 2)
    assert program.startretries == 0
    assert program.starttime == 0.5
    assert program.stopsignal == signal.SIGUSR1
    assert program.stopsignal_name == "SIGUSR1"
    assert program.stoptime == 2.0
    assert program.stdout == tmp_path / "logs" / "web.out"
    assert program.stderr is None
    assert program.env == {
        "STARTED_BY": "taskmaster",
        "ANSWER": "42",
        "DEBUG": "True",
        "RATIO": "1.5",
    }
    assert program.workingdir == tmp_path / "work"
    assert program.umask == 0o077


def test_absolute_paths_are_preserved(tmp_path):
    absolute = tmp_path / "somewhere" / "file.log"
    data = make_program(stdout=str(absolute), workingdir=str(tmp_path))
    program = parse(data, tmp_path / "config-dir").programs["web"]

    assert program.stdout == absolute.resolve()
    assert program.workingdir == tmp_path.resolve()


def test_example_config_loads():
    example = Path(__file__).resolve().parents[2] / "examples" / "taskmaster.yml"
    config = load_config(example)

    assert config.source == example.resolve()
    assert set(config.programs) == {"web", "worker"}

    web = config.programs["web"]
    assert web.cmd == "python3 -m http.server 8000"
    assert web.workingdir == example.parent
    assert web.umask == 0o022
    assert web.env == {"PYTHONUNBUFFERED": "1"}
    assert web.stdout == example.parent / "logs" / "web.stdout.log"

    worker = config.programs["worker"]
    assert worker.numprocs == 2
    assert worker.autostart is False
    assert worker.stopsignal == signal.SIGUSR1
    assert worker.stdout is None
    assert worker.stderr is None


def test_program_names_accept_documented_characters(tmp_path):
    data = {
        "programs": {
            "web": {"cmd": "true"},
            "worker_1": {"cmd": "true"},
            "worker-2": {"cmd": "true"},
            "1web": {"cmd": "true"},
            "_hidden": {"cmd": "true"},
        }
    }
    config = parse(data, tmp_path)
    assert len(config.programs) == 5


# ---------------------------------------------------------------------------
# Immutability
# ---------------------------------------------------------------------------


def test_parsed_configuration_is_read_only(tmp_path):
    config = parse(make_program(), tmp_path)
    program = config.programs["web"]

    with pytest.raises(FrozenInstanceError):
        program.name = "other"  # type: ignore[misc]
    with pytest.raises(TypeError):
        config.programs["other"] = program  # type: ignore[index]
    with pytest.raises(TypeError):
        program.env["NEW"] = "x"  # type: ignore[index]


# ---------------------------------------------------------------------------
# Field normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"), [(0, (0,)), (2, (2,)), ([0, 2, 3], (0, 2, 3)), ([], ())]
)
def test_exitcodes_forms(tmp_path, raw, expected):
    program = parse(make_program(exitcodes=raw), tmp_path).programs["web"]
    assert program.exitcodes == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("TERM", signal.SIGTERM),
        ("SIGTERM", signal.SIGTERM),
        ("term", signal.SIGTERM),
        ("USR1", signal.SIGUSR1),
        ("sigusr1", signal.SIGUSR1),
        ("KILL", signal.SIGKILL),
    ],
)
def test_stopsignal_forms(tmp_path, raw, expected):
    program = parse(make_program(stopsignal=raw), tmp_path).programs["web"]
    assert program.stopsignal == expected
    assert program.stopsignal_name == signal.Signals(expected).name


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (18, 0o22),
        (0o077, 0o077),
        ("022", 0o22),
        ("0o22", 0o22),
        ("0O22", 0o22),
        ("777", 0o777),
        ("0", 0),
        (0, 0),
    ],
)
def test_umask_accepted_forms(tmp_path, raw, expected):
    program = parse(make_program(umask=raw), tmp_path).programs["web"]
    assert program.umask == expected


@pytest.mark.parametrize(
    ("yaml_value", "expected"),
    [
        ("022", 0o22),  # YAML 1.1 already parses leading-zero ints as octal
        ("'022'", 0o22),
        ("0o22", 0o22),  # PyYAML leaves this as a string
        ("077", 0o77),
        ("'777'", 0o777),
        ("18", 18),
    ],
)
def test_umask_yaml_forms(tmp_path, yaml_value, expected):
    path = write_config(
        tmp_path,
        f"programs:\n  web:\n    cmd: sleep 10\n    umask: {yaml_value}\n",
    )
    assert load_config(path).programs["web"].umask == expected


@pytest.mark.parametrize("field", ["starttime", "stoptime"])
def test_zero_times_are_allowed(tmp_path, field):
    program = parse(make_program(**{field: 0}), tmp_path).programs["web"]
    assert getattr(program, field) == 0.0


def test_env_null_is_empty_mapping(tmp_path):
    program = parse(make_program(env=None), tmp_path).programs["web"]
    assert program.env == {}


def test_env_scalar_values_are_stringified(tmp_path):
    program = parse(
        make_program(env={"STR": "x", "INT": 42, "FLOAT": 1.5, "BOOL": True}),
        tmp_path,
    ).programs["web"]
    assert dict(program.env) == {
        "STR": "x",
        "INT": "42",
        "FLOAT": "1.5",
        "BOOL": "True",
    }


@pytest.mark.parametrize("raw", ["NONE", "none", " None "])
def test_output_none_means_discard(tmp_path, raw):
    program = parse(make_program(stdout=raw, stderr=raw), tmp_path).programs["web"]
    assert program.stdout is None
    assert program.stderr is None


# ---------------------------------------------------------------------------
# Validation errors: structure and unknown options
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("data", [[], "programs", 42, None, True])
def test_root_must_be_mapping(tmp_path, data):
    with pytest.raises(ConfigError, match="config: expected a mapping"):
        parse(data, tmp_path)


@pytest.mark.parametrize("data", [{}, {"daemon": {}}])
def test_programs_section_is_required(tmp_path, data):
    with pytest.raises(ConfigError, match="programs: missing required mapping"):
        parse(data, tmp_path)


@pytest.mark.parametrize("programs", [[], "web", None, 42])
def test_programs_must_be_mapping(tmp_path, programs):
    with pytest.raises(ConfigError, match="programs: expected a mapping"):
        parse({"programs": programs}, tmp_path)


def test_program_entry_must_be_mapping(tmp_path):
    with pytest.raises(ConfigError, match="programs.web: expected a mapping"):
        parse({"programs": {"web": ["sleep", "10"]}}, tmp_path)


@pytest.mark.parametrize("daemon", [[], "x", 42])
def test_daemon_must_be_mapping(tmp_path, daemon):
    with pytest.raises(ConfigError, match="daemon: expected a mapping"):
        parse({"daemon": daemon, "programs": {}}, tmp_path)


def test_unknown_top_level_key(tmp_path):
    with pytest.raises(ConfigError) as excinfo:
        parse({"extra": 1, "programs": {}}, tmp_path)
    assert "config: unknown option(s): 'extra'" in str(excinfo.value)


def test_unknown_daemon_key(tmp_path):
    with pytest.raises(ConfigError) as excinfo:
        parse({"daemon": {"logfile": "x", "loglevel": "debug"}, "programs": {}}, tmp_path)
    assert "daemon: unknown option(s): 'loglevel'" in str(excinfo.value)


def test_unknown_program_key(tmp_path):
    with pytest.raises(ConfigError) as excinfo:
        parse(make_program(restart="always"), tmp_path)
    assert "programs.web: unknown option(s): 'restart'" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Validation errors: programs
# ---------------------------------------------------------------------------


def test_missing_cmd(tmp_path):
    with pytest.raises(ConfigError) as excinfo:
        parse({"programs": {"web": {"numprocs": 1}}}, tmp_path)
    assert "programs.web.cmd: missing required option" in str(excinfo.value)


@pytest.mark.parametrize("cmd", ["", "   ", 123, None, ["sleep", "10"]])
def test_invalid_cmd(tmp_path, cmd):
    with pytest.raises(ConfigError) as excinfo:
        parse(make_program(cmd=cmd), tmp_path)
    assert "programs.web.cmd: must be a non-empty string" in str(excinfo.value)


@pytest.mark.parametrize("name", ["bad name", "a/b", "-bad", "a.b", "web:00", "web\n"])
def test_invalid_program_name(tmp_path, name):
    with pytest.raises(ConfigError, match="invalid program name"):
        parse({"programs": {name: {"cmd": "true"}}}, tmp_path)


def test_non_string_program_name(tmp_path):
    with pytest.raises(ConfigError, match="programs: program names must be strings"):
        parse({"programs": {1: {"cmd": "true"}}}, tmp_path)


@pytest.mark.parametrize("numprocs", [0, -1, True, "2", 1.5, None])
def test_invalid_numprocs(tmp_path, numprocs):
    with pytest.raises(ConfigError) as excinfo:
        parse(make_program(numprocs=numprocs), tmp_path)
    assert "programs.web.numprocs" in str(excinfo.value)


@pytest.mark.parametrize("autostart", ["true", 1, 0, None, []])
def test_invalid_autostart(tmp_path, autostart):
    with pytest.raises(ConfigError) as excinfo:
        parse(make_program(autostart=autostart), tmp_path)
    assert "programs.web.autostart: must be true or false" in str(excinfo.value)


@pytest.mark.parametrize("autorestart", ["always", "never", "unexpected"])
def test_valid_autorestart_values(tmp_path, autorestart):
    program = parse(make_program(autorestart=autorestart), tmp_path).programs["web"]
    assert program.autorestart is Autorestart(autorestart)


@pytest.mark.parametrize("autorestart", ["sometimes", "ALWAYS", True, 1, None, ["always"]])
def test_invalid_autorestart(tmp_path, autorestart):
    with pytest.raises(ConfigError) as excinfo:
        parse(make_program(autorestart=autorestart), tmp_path)
    assert "programs.web.autorestart" in str(excinfo.value)


@pytest.mark.parametrize(
    "exitcodes",
    [True, "0", 1.5, 256, -1, [0, "1"], [256], [True], {"a": 1}],
)
def test_invalid_exitcodes(tmp_path, exitcodes):
    with pytest.raises(ConfigError) as excinfo:
        parse(make_program(exitcodes=exitcodes), tmp_path)
    assert "programs.web.exitcodes" in str(excinfo.value)


@pytest.mark.parametrize("startretries", [-1, True, 1.5, "3", None])
def test_invalid_startretries(tmp_path, startretries):
    with pytest.raises(ConfigError) as excinfo:
        parse(make_program(startretries=startretries), tmp_path)
    assert "programs.web.startretries" in str(excinfo.value)


@pytest.mark.parametrize("field", ["starttime", "stoptime"])
@pytest.mark.parametrize("bad", [-0.1, -1, True, "1", float("nan"), float("inf"), None])
def test_invalid_times(tmp_path, field, bad):
    with pytest.raises(ConfigError) as excinfo:
        parse(make_program(**{field: bad}), tmp_path)
    assert f"programs.web.{field}" in str(excinfo.value)


@pytest.mark.parametrize("stopsignal", ["BOGUS", "", "   ", 15, None, "SIG9"])
def test_invalid_stopsignal(tmp_path, stopsignal):
    with pytest.raises(ConfigError) as excinfo:
        parse(make_program(stopsignal=stopsignal), tmp_path)
    assert "programs.web.stopsignal" in str(excinfo.value)


@pytest.mark.parametrize("field", ["stdout", "stderr"])
@pytest.mark.parametrize("value", [1, "", "   ", None, []])
def test_invalid_output_paths(tmp_path, field, value):
    with pytest.raises(ConfigError) as excinfo:
        parse(make_program(**{field: value}), tmp_path)
    assert f"programs.web.{field}" in str(excinfo.value)


@pytest.mark.parametrize(
    "bad_env",
    [
        ["A=1"],
        {"": "x"},
        {1: "x"},
        {"A=B": "x"},
        {"A\x00B": "x"},
        {"A": None},
        {"A": ["x"]},
        {"A": {"x": 1}},
        {"A": "x\x00y"},
    ],
)
def test_invalid_env(tmp_path, bad_env):
    with pytest.raises(ConfigError) as excinfo:
        parse(make_program(env=bad_env), tmp_path)
    assert "programs.web.env" in str(excinfo.value)


@pytest.mark.parametrize("umask", [999, -1, 0o1000, "088", "abc", "0o8", "", True, 1.5, None])
def test_invalid_umask(tmp_path, umask):
    with pytest.raises(ConfigError) as excinfo:
        parse(make_program(umask=umask), tmp_path)
    assert "programs.web.umask" in str(excinfo.value)


@pytest.mark.parametrize("workingdir", [None, "", "   ", 5, []])
def test_invalid_workingdir(tmp_path, workingdir):
    with pytest.raises(ConfigError) as excinfo:
        parse(make_program(workingdir=workingdir), tmp_path)
    assert "programs.web.workingdir" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Validation errors: daemon paths and file loading
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["logfile", "pidfile", "socket"])
@pytest.mark.parametrize("value", [None, "", 5, []])
def test_invalid_daemon_paths(tmp_path, key, value):
    with pytest.raises(ConfigError) as excinfo:
        parse({"daemon": {key: value}, "programs": {}}, tmp_path)
    assert f"daemon.{key}" in str(excinfo.value)


def test_load_missing_file(tmp_path):
    missing = tmp_path / "nope.yml"
    with pytest.raises(ConfigError, match="cannot read configuration file") as excinfo:
        load_config(missing)
    assert str(missing) in str(excinfo.value)


def test_load_invalid_yaml(tmp_path):
    path = write_config(tmp_path, "programs: [unclosed\n")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(path)


def test_load_empty_file(tmp_path):
    path = write_config(tmp_path, "")
    with pytest.raises(ConfigError, match="config: expected a mapping"):
        load_config(path)


def test_load_invalid_utf8(tmp_path):
    path = tmp_path / "taskmaster.yml"
    path.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ConfigError, match="not valid UTF-8"):
        load_config(path)
