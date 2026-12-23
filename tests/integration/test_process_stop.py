"""Integration tests for signalling and graceful-to-forced stopping.

Real processes are started and stopped with SIGTERM, custom stop signals, and
SIGKILL escalation.  Readiness files avoid races against interpreter startup,
and generous-but-bounded timeouts keep tests fast without flakiness.
"""

from __future__ import annotations

import os
import signal
import time

import pytest

from taskmaster.model import ProgramConfig
from taskmaster.process import SubprocessBackend
from tests.helpers import (
    drive_until_exit,
    fixture_cmd,
    pid_is_alive,
    python_cmd,
    running_process,
    wait_for_file_text,
    wait_until,
)

pytestmark = pytest.mark.integration


def make_program(**overrides) -> ProgramConfig:
    fields = {"name": "worker", "cmd": "true"}
    fields.update(overrides)
    return ProgramConfig(**fields)


def parse_ready_pids(text: str) -> tuple[int, int]:
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "ready":
            return int(parts[1]), int(parts[2])
    raise AssertionError(f"no ready line in output: {text!r}")


def test_signal_group_terminates_live_process_and_then_reports_gone():
    backend = SubprocessBackend()
    program = make_program(cmd=python_cmd("import time; time.sleep(30)", exec_replace=True))

    with running_process(backend, program) as managed:
        assert managed.request_stop(time.monotonic()) is True
        assert drive_until_exit(managed) == -signal.SIGTERM
        # The child was reaped by poll(); the backend must refuse to signal it.
        assert backend.signal_group(managed.handle, signal.SIGTERM) is False


def test_graceful_process_exits_zero_before_stoptime(tmp_path):
    backend = SubprocessBackend()
    out = tmp_path / "graceful.out"
    program = make_program(
        cmd=fixture_cmd("graceful_term.py", "0.1"),
        stopsignal=signal.SIGTERM,
        stoptime=3.0,
        stdout=out,
    )

    with running_process(backend, program) as managed:
        wait_for_file_text(out, "ready")
        started_stop = time.monotonic()

        assert managed.request_stop(started_stop) is True
        assert managed.stop_deadline == pytest.approx(started_stop + 3.0)
        assert drive_until_exit(managed, timeout=3.0) == 0
        elapsed = time.monotonic() - started_stop

        assert elapsed < 3.0
        assert managed.kill_attempted is False
        text = out.read_text(encoding="utf-8")
        assert "got-term" in text


def test_stubborn_process_is_sigkilled_after_stoptime(tmp_path):
    backend = SubprocessBackend()
    out = tmp_path / "stubborn.out"
    program = make_program(
        cmd=fixture_cmd("ignore_term.py"),
        stopsignal=signal.SIGTERM,
        stoptime=0.3,
        stdout=out,
    )

    with running_process(backend, program) as managed:
        wait_for_file_text(out, "ready")
        started_stop = time.monotonic()

        assert managed.request_stop(started_stop) is True
        assert managed.enforce_stop(started_stop + 0.29) is False
        assert managed.poll() is None  # SIGTERM was ignored; still in grace time

        assert drive_until_exit(managed, timeout=3.0) == -signal.SIGKILL
        elapsed = time.monotonic() - started_stop

        assert elapsed >= 0.3
        assert managed.kill_attempted is True


def test_zero_stoptime_sends_sigkill_immediately(tmp_path):
    backend = SubprocessBackend()
    out = tmp_path / "zero.out"
    program = make_program(
        cmd=fixture_cmd("ignore_term.py"),
        stopsignal=signal.SIGTERM,
        stoptime=0.0,
        stdout=out,
    )

    with running_process(backend, program) as managed:
        wait_for_file_text(out, "ready")
        started_stop = time.monotonic()

        assert managed.request_stop(started_stop) is True
        assert managed.stop_deadline == started_stop
        assert managed.enforce_stop(started_stop) is True
        assert drive_until_exit(managed, timeout=2.0) == -signal.SIGKILL
        assert managed.kill_attempted is True


def test_custom_stop_signal_is_sent(tmp_path):
    backend = SubprocessBackend()
    out = tmp_path / "usr1.out"
    code = (
        "import signal, sys, time\n"
        "def handler(signum, frame):\n"
        "    print('got-usr1', flush=True)\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGUSR1, handler)\n"
        "print('ready', flush=True)\n"
        "while True:\n"
        "    time.sleep(0.05)\n"
    )
    program = make_program(
        cmd=python_cmd(code, exec_replace=True),
        stopsignal=signal.SIGUSR1,
        stoptime=2.0,
        stdout=out,
    )

    with running_process(backend, program) as managed:
        wait_for_file_text(out, "ready")
        assert managed.request_stop(time.monotonic()) is True
        assert drive_until_exit(managed, timeout=3.0) == 0
        assert "got-usr1" in out.read_text(encoding="utf-8")
        assert managed.kill_attempted is False


def test_sigkill_of_group_reaches_grandchild(tmp_path):
    backend = SubprocessBackend()
    out = tmp_path / "tree.out"
    program = make_program(
        cmd=fixture_cmd("spawn_child.py"),
        stopsignal=signal.SIGTERM,
        stoptime=0.3,
        stdout=out,
    )

    with running_process(backend, program) as managed:
        text = wait_for_file_text(out, "ready")
        parent_pid, child_pid = parse_ready_pids(text)
        assert parent_pid == managed.pid
        assert pid_is_alive(child_pid)

        try:
            started_stop = time.monotonic()
            assert managed.request_stop(started_stop) is True
            assert managed.enforce_stop(started_stop + 0.29) is False
            assert managed.poll() is None

            assert drive_until_exit(managed, timeout=3.0) == -signal.SIGKILL
            elapsed = time.monotonic() - started_stop
            assert elapsed >= 0.3

            wait_until(
                lambda: not pid_is_alive(child_pid),
                timeout=3.0,
                message=f"grandchild {child_pid} survived the group SIGKILL",
            )
        finally:
            if pid_is_alive(child_pid):
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def test_request_stop_after_process_exited_is_refused():
    backend = SubprocessBackend()
    program = make_program(cmd="exit 0", stoptime=0.0)

    with running_process(backend, program) as managed:
        assert drive_until_exit(managed) == 0
        assert managed.request_stop(10.0) is False
        assert managed.enforce_stop(10.0) is False
        assert managed.kill_attempted is True
