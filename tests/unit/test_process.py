"""Unit tests for process policy and backend edge cases (no real children).

The state/timer logic of ``ManagedProcess`` is tested against ``FakeBackend``
so deadlines and signal ordering are exact.  ``SubprocessBackend`` branches
that do not need a real child (foreign handles, already-reaped processes,
``ProcessLookupError``, ``PermissionError``) are tested with monkeypatch.
"""

from __future__ import annotations

import signal
from types import SimpleNamespace

import pytest

from taskmaster.model import ProgramConfig
from taskmaster.process import (
    ManagedProcess,
    SubprocessBackend,
    SubprocessHandle,
)
from tests.fakes import FakeBackend, FakeHandle


def make_program(**overrides) -> ProgramConfig:
    fields = {
        "name": "worker",
        "cmd": "sleep 5",
        "stopsignal": signal.SIGTERM,
        "stoptime": 5.0,
    }
    fields.update(overrides)
    return ProgramConfig(**fields)


def start(backend: FakeBackend | None = None, **overrides):
    backend = backend or FakeBackend(started_at=12.5)
    managed = ManagedProcess.start(backend, make_program(**overrides), "worker_00")
    return backend, managed


def make_subprocess_handle(returncode: int | None) -> SubprocessHandle:
    """Build a handle around a dummy Popen-like object for branch tests."""
    popen = SimpleNamespace(returncode=returncode)
    return SubprocessHandle(
        instance_name="worker_00",
        pid=4242,
        started_at=0.0,
        popen=popen,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# ManagedProcess construction and pass-through properties
# ---------------------------------------------------------------------------


def test_start_spawns_through_backend_and_exposes_fields():
    backend = FakeBackend(started_at=12.5, first_pid=4242)
    program = make_program()
    managed = ManagedProcess.start(backend, program, "worker_00")

    assert managed.instance_name == "worker_00"
    assert managed.pid == 4242
    assert managed.started_at == 12.5
    assert managed.stop_deadline is None
    assert managed.kill_attempted is False

    assert len(backend.spawned) == 1
    spawned_program, spawned_name, spawned_handle = backend.spawned[0]
    assert spawned_program is program
    assert spawned_name == "worker_00"
    assert managed.handle is spawned_handle


def test_constructor_wraps_existing_handle():
    backend = FakeBackend()
    program = make_program()
    handle = FakeHandle(instance_name="manual_01", pid=77, started_at=3.0)
    managed = ManagedProcess(backend, program, handle)

    assert managed.handle is handle
    assert managed.instance_name == "manual_01"
    assert managed.pid == 77
    assert managed.started_at == 3.0
    assert managed.stop_deadline is None
    assert managed.kill_attempted is False


def test_poll_returns_none_while_running_then_exit_code():
    backend, managed = start()
    assert managed.poll() is None

    managed.handle.exit_code = 7

    assert managed.poll() == 7
    assert managed.poll() == 7


# ---------------------------------------------------------------------------
# ManagedProcess request_stop / enforce_stop
# ---------------------------------------------------------------------------


def test_request_stop_sends_configured_signal_and_sets_deadline():
    backend, managed = start(stopsignal=signal.SIGUSR1, stoptime=2.5)

    assert managed.request_stop(now=100.0) is True
    assert managed.stop_deadline == 102.5
    assert backend.signal_log == [("worker_00", signal.SIGUSR1)]
    assert managed.kill_attempted is False


def test_request_stop_is_idempotent():
    backend, managed = start(stoptime=5.0)

    assert managed.request_stop(10.0) is True
    assert managed.request_stop(11.0) is False

    assert managed.stop_deadline == 15.0
    assert backend.signal_log == [("worker_00", signal.SIGTERM)]


def test_request_stop_on_exited_process_does_not_signal():
    backend, managed = start(stoptime=5.0)
    managed.handle.exit_code = 0

    assert managed.request_stop(10.0) is False
    assert managed.stop_deadline == 15.0
    assert backend.signal_log == []


def test_enforce_stop_does_nothing_without_request():
    backend, managed = start()

    assert managed.enforce_stop(1_000_000.0) is False
    assert managed.kill_attempted is False
    assert backend.signal_log == []


def test_enforce_stop_waits_for_deadline_then_sends_sigkill_once():
    backend, managed = start(stoptime=5.0)
    managed.request_stop(100.0)

    assert managed.enforce_stop(104.999) is False
    assert managed.kill_attempted is False
    assert backend.signal_log == [("worker_00", signal.SIGTERM)]

    assert managed.enforce_stop(105.0) is True
    assert managed.kill_attempted is True
    assert backend.signal_log == [
        ("worker_00", signal.SIGTERM),
        ("worker_00", signal.SIGKILL),
    ]

    assert managed.enforce_stop(106.0) is False
    assert len(backend.signal_log) == 2


def test_zero_stoptime_escalates_immediately():
    backend, managed = start(stoptime=0.0)

    assert managed.request_stop(50.0) is True
    assert managed.stop_deadline == 50.0
    assert managed.enforce_stop(50.0) is True
    assert backend.signal_log == [
        ("worker_00", signal.SIGTERM),
        ("worker_00", signal.SIGKILL),
    ]


def test_custom_stopsignal_is_used_for_request_only():
    backend, managed = start(stopsignal=signal.SIGINT, stoptime=0.0)

    managed.request_stop(5.0)
    managed.enforce_stop(5.0)

    signals = [sig for _, sig in backend.signal_log]
    assert signals == [signal.SIGINT, signal.SIGKILL]


def test_enforce_stop_after_process_exited_is_not_retried():
    backend, managed = start(stoptime=1.0)
    managed.request_stop(10.0)
    managed.handle.exit_code = -signal.SIGTERM

    # The process is already gone, so the backend refuses to signal it.
    assert managed.enforce_stop(11.0) is False
    assert managed.kill_attempted is True
    assert managed.enforce_stop(12.0) is False
    assert backend.signal_log == [("worker_00", signal.SIGTERM)]


# ---------------------------------------------------------------------------
# SubprocessBackend branches that need no real child
# ---------------------------------------------------------------------------


def test_poll_rejects_foreign_handle():
    backend = SubprocessBackend()

    with pytest.raises(TypeError, match="own spawn"):
        backend.poll(object())  # type: ignore[arg-type]


def test_signal_group_rejects_foreign_handle():
    backend = SubprocessBackend()

    with pytest.raises(TypeError, match="own spawn"):
        backend.signal_group(object(), signal.SIGTERM)  # type: ignore[arg-type]


def test_signal_group_never_signals_reaped_process(monkeypatch):
    backend = SubprocessBackend()
    handle = make_subprocess_handle(returncode=0)
    calls = []

    def fake_killpg(pid, sig):
        calls.append((pid, sig))

    monkeypatch.setattr("taskmaster.process.os.killpg", fake_killpg)

    assert backend.signal_group(handle, signal.SIGTERM) is False
    assert calls == []


def test_signal_group_returns_false_when_group_disappears(monkeypatch):
    backend = SubprocessBackend()
    handle = make_subprocess_handle(returncode=None)
    calls = []

    def fake_killpg(pid, sig):
        calls.append((pid, sig))
        raise ProcessLookupError

    monkeypatch.setattr("taskmaster.process.os.killpg", fake_killpg)

    assert backend.signal_group(handle, signal.SIGTERM) is False
    assert calls == [(4242, signal.SIGTERM)]


def test_signal_group_sends_to_process_group(monkeypatch):
    backend = SubprocessBackend()
    handle = make_subprocess_handle(returncode=None)
    calls = []

    def fake_killpg(pid, sig):
        calls.append((pid, sig))

    monkeypatch.setattr("taskmaster.process.os.killpg", fake_killpg)

    assert backend.signal_group(handle, signal.SIGUSR1) is True
    assert calls == [(4242, signal.SIGUSR1)]


def test_signal_group_propagates_permission_error(monkeypatch):
    backend = SubprocessBackend()
    handle = make_subprocess_handle(returncode=None)

    def deny(pid, sig):
        raise PermissionError("not allowed")

    monkeypatch.setattr("taskmaster.process.os.killpg", deny)

    with pytest.raises(PermissionError, match="not allowed"):
        backend.signal_group(handle, signal.SIGTERM)
