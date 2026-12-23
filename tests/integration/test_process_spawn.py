"""Integration tests for spawning processes and capturing their output.

These tests start real short-lived children through ``SubprocessBackend`` and
verify spawn parameters (shell, session, cwd, env, umask, output redirection)
without relying on fixed sleeps: readiness is observed through files and exits
are detected with polling loops.
"""

from __future__ import annotations

import os
import time

import pytest

from taskmaster.model import ProgramConfig
from taskmaster.process import ProcessSpawnError, SubprocessBackend
from tests.helpers import (
    drive_until_exit,
    python_cmd,
    running_process,
)

pytestmark = pytest.mark.integration


def make_program(**overrides) -> ProgramConfig:
    fields = {"name": "worker", "cmd": "true"}
    fields.update(overrides)
    return ProgramConfig(**fields)


def test_spawn_returns_handle_for_running_process():
    backend = SubprocessBackend()
    program = make_program(cmd=python_cmd("import time; time.sleep(30)", exec_replace=True))

    before = time.monotonic()
    with running_process(backend, program) as managed:
        after = time.monotonic()

        assert managed.instance_name == "test_00"
        assert managed.pid > 0
        assert managed.pid != os.getpid()
        assert before <= managed.started_at <= after
        assert managed.poll() is None


def test_started_at_uses_injected_clock():
    backend = SubprocessBackend(monotonic=lambda: 123.5)
    program = make_program(cmd=python_cmd("import time; time.sleep(30)", exec_replace=True))

    with running_process(backend, program) as managed:
        assert managed.started_at == 123.5


def test_child_is_session_and_process_group_leader(tmp_path):
    backend = SubprocessBackend()
    out = tmp_path / "ids.txt"
    code = "import os; print(os.getpid(), os.getpgrp(), os.getsid(0), flush=True)"
    program = make_program(cmd=python_cmd(code, exec_replace=True), stdout=out)

    with running_process(backend, program) as managed:
        assert drive_until_exit(managed) == 0
        pid, pgrp, sid = map(int, out.read_text(encoding="utf-8").split())

        assert pid == managed.pid
        assert pgrp == managed.pid
        assert sid == managed.pid
        assert pgrp != os.getpgrp()  # not in the test runner's process group


def test_poll_returns_exit_code_and_caches_it():
    backend = SubprocessBackend()
    program = make_program(cmd=python_cmd("import sys; sys.exit(7)", exec_replace=True))

    with running_process(backend, program) as managed:
        assert drive_until_exit(managed) == 7
        assert managed.poll() == 7
        assert managed.poll() == 7


def test_shell_features_output_redirection_creates_parents_and_appends(tmp_path):
    backend = SubprocessBackend()
    out = tmp_path / "nested" / "logs" / "out.log"
    err = tmp_path / "nested" / "logs" / "err.log"
    assert not out.parent.exists()

    program = make_program(
        cmd="echo out1; echo err1 >&2; echo out2; exit 3",
        stdout=out,
        stderr=err,
    )
    with running_process(backend, program) as managed:
        assert drive_until_exit(managed) == 3
        assert out.read_text(encoding="utf-8") == "out1\nout2\n"
        assert err.read_text(encoding="utf-8") == "err1\n"

    append_program = make_program(cmd="echo third", stdout=out)
    with running_process(backend, append_program) as managed:
        assert drive_until_exit(managed) == 0
        assert out.read_text(encoding="utf-8") == "out1\nout2\nthird\n"


def test_output_none_discards_large_stdout_and_stderr(tmp_path):
    backend = SubprocessBackend()
    code = (
        "import sys; sys.stdout.write('x' * 200_000); sys.stderr.write('e' * 200_000); sys.exit(4)"
    )
    program = make_program(
        cmd=python_cmd(code, exec_replace=True),
        stdout=None,
        stderr=None,
    )

    with running_process(backend, program) as managed:
        # Passes quickly because output goes to /dev/null, not an unread pipe.
        assert drive_until_exit(managed, timeout=3.0) == 4


def test_workingdir_and_env_merge_with_program_overrides(tmp_path):
    workdir = tmp_path / "work"
    workdir.mkdir()
    out = tmp_path / "env.txt"
    backend = SubprocessBackend(
        base_env={
            "BASE_ONLY": "from-base",
            "OVERRIDE": "from-base",
            "PATH": os.environ.get("PATH", ""),
        }
    )
    code = (
        "import os; "
        "print(os.getcwd()); "
        "print(os.environ['BASE_ONLY']); "
        "print(os.environ['OVERRIDE']); "
        "print(os.environ['ADDED'])"
    )
    program = make_program(
        cmd=python_cmd(code, exec_replace=True),
        workingdir=workdir,
        env={"OVERRIDE": "from-program", "ADDED": "42"},
        stdout=out,
    )

    with running_process(backend, program) as managed:
        assert drive_until_exit(managed) == 0
        lines = out.read_text(encoding="utf-8").splitlines()

    assert lines == [str(workdir.resolve()), "from-base", "from-program", "42"]
    assert "ADDED" not in os.environ  # child env never mutates the parent's


def test_default_env_inherits_current_os_environ(tmp_path, monkeypatch):
    monkeypatch.setenv("TM_PARENT_VALUE", "hello-parent")
    out = tmp_path / "env.txt"
    backend = SubprocessBackend()
    code = "import os; print(os.environ['TM_PARENT_VALUE'], os.environ['TM_CHILD_VALUE'])"
    program = make_program(
        cmd=python_cmd(code, exec_replace=True),
        env={"TM_CHILD_VALUE": "child"},
        stdout=out,
    )

    with running_process(backend, program) as managed:
        assert drive_until_exit(managed) == 0

    assert out.read_text(encoding="utf-8") == "hello-parent child\n"


def test_umask_is_applied_to_child(tmp_path):
    out = tmp_path / "umask.txt"
    backend = SubprocessBackend()
    code = "import os; old = os.umask(0); print(oct(old))"
    program = make_program(
        cmd=python_cmd(code, exec_replace=True),
        stdout=out,
        umask=0o077,
    )

    with running_process(backend, program) as managed:
        assert drive_until_exit(managed) == 0

    assert out.read_text(encoding="utf-8").strip() == "0o77"


def test_missing_command_exits_127_from_shell_not_spawn_error(tmp_path):
    backend = SubprocessBackend()
    err = tmp_path / "err.txt"
    missing = "taskmaster_definitely_missing_command_xyz"
    program = make_program(cmd=missing, stderr=err)

    with running_process(backend, program) as managed:
        assert drive_until_exit(managed) == 127

    assert missing in err.read_text(encoding="utf-8")


def test_spawn_failure_for_missing_working_directory(tmp_path):
    backend = SubprocessBackend()
    program = make_program(
        cmd="true",
        workingdir=tmp_path / "does-not-exist",
    )

    with pytest.raises(ProcessSpawnError) as excinfo:
        backend.spawn(program, "worker_00")

    message = str(excinfo.value)
    assert "worker_00" in message
    assert "failed to start 'true'" in message


def test_spawn_failure_for_invalid_output_path(tmp_path):
    backend = SubprocessBackend()
    # Passing a directory as stdout makes opening it in append mode fail.
    program = make_program(cmd="true", stdout=tmp_path)

    with pytest.raises(ProcessSpawnError) as excinfo:
        backend.spawn(program, "worker_00")

    assert "worker_00" in str(excinfo.value)
    assert "failed to start" in str(excinfo.value)


def test_parent_does_not_keep_output_file_open_after_spawn(tmp_path):
    backend = SubprocessBackend()
    out = tmp_path / "held.log"
    program = make_program(
        cmd=python_cmd("import time; time.sleep(30)", exec_replace=True),
        stdout=out,
    )

    with running_process(backend, program) as managed:
        assert managed.poll() is None
        assert out.exists()
        assert str(out.resolve()) not in _parent_open_fd_targets()


def _parent_open_fd_targets() -> list[str]:
    targets: list[str] = []
    for entry in os.scandir("/proc/self/fd"):
        try:
            targets.append(os.readlink(entry.path))
        except OSError:
            # The scandir dir fd itself may disappear while reading it.
            continue
    return targets
