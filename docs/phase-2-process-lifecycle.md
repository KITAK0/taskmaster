# Phase 2 — Process lifecycle explained

This note explains what `taskmaster/process.py` does, why each decision was
made, and which test proves it. Read it before the defense: being able to draw
the stop timeline and explain `Popen.poll()` versus `waitpid(-1)` is worth more
than memorizing code.

## The two objects

```
ProgramConfig (from config.py)
        │
        ▼
SubprocessBackend.spawn(program, "web_00")
        │  fork + exec /bin/sh -c <cmd>
        ▼
SubprocessHandle(instance_name, pid, started_at, popen)
        │
        ▼
ManagedProcess(backend, program, handle)
   poll()          -> exit code or None (non-blocking)
   request_stop(t) -> stopsignal to process group, deadline = t + stoptime
   enforce_stop(t) -> SIGKILL to process group when t >= deadline
```

Why two layers?

- **`SubprocessBackend`** owns every OS call: `Popen`, `poll`, `os.killpg`.
  Swapping in a fake backend (tests/fakes.py) lets Phase 3 test restart policy
  and timers without spawning anything.
- **`ManagedProcess`** owns one instance's stop timer. It contains no OS calls
  itself; it delegates to the backend. That makes deadline behaviour exact and
  deterministic to test with `FakeBackend` and a fake clock value.

## How `spawn()` launches a child

The `Popen` call maps config fields directly to OS behaviour:

| Config / setting | `Popen` argument | Why |
|---|---|---|
| `cmd` | `["/bin/sh", "-c", program.cmd]` | Shell syntax (`\|`, `&&`, `>`, `$VARS`) works exactly like in the subject example. Explicit list avoids `shell=True` surprises. |
| `workingdir` | `cwd=program.workingdir` | Child starts in that directory; an invalid directory raises at spawn time. |
| `env` | `env={**base_env, **program.env}` | Child inherits the daemon's environment, with program values overriding; parent's `os.environ` is never modified. |
| `umask` | `umask=program.umask` | Applied in the child by `subprocess` (Python 3.9+ supports this directly). No `preexec_fn`, which is unsafe and hard to debug. |
| stdout/stderr `NONE` | `subprocess.DEVNULL` | Output is discarded, never enters a pipe, so a chatty child cannot block on a full buffer. |
| stdout/stderr path | file opened `"ab"` | Append mode keeps old output across restarts. Parent directories are created if needed. |
| — | `stdin=subprocess.DEVNULL` | A supervised daemon should not read the controlling terminal or steal input from the control shell. |
| — | `start_new_session=True` | Child becomes session + process-group leader: `pid == pgid == sid`. |
| — | `close_fds=True` | Child does not inherit the daemon's sockets, log files, or other children's descriptors. |

### Why output files are opened in the parent then closed

`_open_output` returns either `DEVNULL` or an opened file registered on an
`ExitStack`. `Popen` duplicates/inherits the descriptor into the child before
returning to the parent; the `with ExitStack()` block then closes the parent's
copy immediately.

- If the parent kept the handle open, descriptors would leak with every restart.
- The child keeps its own duplicate, so writes still go to the file.
- If opening stdout succeeds but stderr fails, `ExitStack` closes stdout too.
- Any `OSError` while creating directories/opening files or starting the process
  is wrapped in `ProcessSpawnError` with the instance name and command.

### Shell `exec` matters

`/bin/sh -c "python script.py"` may either `exec` Python (replacing the shell,
same pid) or fork Python and wait (different pid). Our tests use an explicit
`exec` prefix in `python_cmd(..., exec_replace=True)` / `fixture_cmd` whenever
they check the child's pid or wait for signals, so tests never depend on the
shell's optimization. In production, signals go to the whole process group, so
both shapes work.

### Command not found is not a spawn error

`/bin/sh` itself always exists here. If the configured command is missing, the
shell starts fine and exits with status **127**. Spawning succeeds and `poll()`
reports `127`; only real launch problems (bad `cwd`, unopenable output path,
missing `/bin/sh`) raise `ProcessSpawnError`.

## Process groups, sessions, and signals

`start_new_session=True` calls `setsid()` in the child between fork and exec.
The child becomes:

- a new session leader,
- a new process-group leader,
- `sid == pgid == pid`.

Therefore `os.killpg(handle.pid, sig)` reaches the shell *and* every process it
started that stayed in the same group — including grandchildren (`spawn_child.py`
proves this). Sending the signal to only the child pid would leave grandchildren
running if the child exits first.

`signal_group` has three outcomes:

1. **Sent:** returns `True`.
2. **Already reaped** (`popen.returncode is not None`): returns `False` and
   never calls `killpg`. The pid, and thus the process-group id, might already
   belong to an unrelated process. This is the PID-reuse guard.
3. **`ProcessLookupError`** (group vanished between poll and kill): returns
   `False`; this is a race, not an error.
   `PermissionError` is not swallowed — it means the process is not ours.

## Reaping children with `poll()`

`SubprocessBackend.poll()` simply calls `Popen.poll()`.

- While alive, it returns `None`.
- After exit, it waits with `WNOHANG`, reaps the zombie, caches and returns
  the status. Later calls return the cached value without reaping again.
- Exit status convention: `0..255` for normal exit, **negative** signal number
  when killed by a signal (`-15` for SIGTERM, `-9` for SIGKILL).

**Do not mix this with `os.waitpid(-1, os.WNOHANG)`.** That would reap the
child behind `Popen`'s back; `Popen.poll()` would then raise `ChildProcessError`
and lose the exit code. Pick one ownership model; we picked `Popen`.

## Non-blocking stop: `request_stop` and `enforce_stop`

`ManagedProcess` never calls `sleep` or `wait`. Given monotonic time `t`:

```
t0:        request_stop(t0)
             -> backend.signal_group(handle, program.stopsignal)
             -> stop_deadline = t0 + program.stoptime
             -> returns True; a second call returns False (idempotent)

tick ...   enforce_stop(now)
             -> now < deadline:  False, do nothing
             -> now >= deadline: send SIGKILL once, return True
             -> later calls:     False (kill_attempted already True)

every tick poll()
             -> None while alive, exit status after death
```

- `stoptime = 0` sets `deadline = t0`; the very next `enforce_stop(t0)` sends
  SIGKILL immediately.
- If the process exits during the grace period (well-behaved SIGTERM handler),
  `poll()` returns its status; the event loop sees it exited and stops calling
  `enforce_stop`, so `kill_attempted` stays `False`.
- If `stopsignal` itself is `SIGKILL`, the graceful step still sends it; the
  later escalation is harmless and `signal_group` refuses once reaped.
- Calling `request_stop` on an already-exited process does not signal (backend
  returns `False`) but records the deadline; `enforce_stop` later finds the
  group gone.
- The caller must use **monotonic** time (`time.monotonic`) everywhere;
  wall-clock changes must not shorten or extend `stoptime`.

## Edge cases and current limitations

- **Leader exits before grandchildren:** if the direct child exits and is
  reaped during the grace period, the backend refuses further group signals to
  avoid PID reuse. A daemonised grandchild that survived its parent is outside
  this model. Standard supervised commands keep the leader alive; our tree test
  uses a leader that ignores SIGTERM so the group SIGKILL reaches both.
- **Shell wrapper:** `cmd` runs under `/bin/sh -c`. Scripts that background all
  their work and exit may leave orphans if they escape the group; not handled.
- **No starttime policy yet:** `started_at` is recorded for Phase 3, which
  decides when a process becomes `RUNNING` or restart-retries.
- **No pipes/log rotation:** output is `/dev/null` or append-only files.
- **Linux/Unix only:** `/proc` is used only by tests; the implementation uses
  POSIX `killpg`, `setsid`, and `Popen.umask`.

## Test map — what proves each piece

Run `pytest tests/unit/test_process.py` for fast tests and
`pytest -m integration` for real processes, or just `pytest`.

| Behaviour | Test |
|---|---|
| `ManagedProcess.start` passes program/name to backend, exposes pid/started_at/handle | `tests/unit/test_process.py::test_start_spawns_through_backend_and_exposes_fields` |
| Constructor wraps an existing handle | `test_constructor_wraps_existing_handle` |
| `poll` passes through `None` then exit code | `test_poll_returns_none_while_running_then_exit_code` |
| `request_stop` sends configured signal, sets `deadline = now + stoptime`, returns True | `test_request_stop_sends_configured_signal_and_sets_deadline` |
| `request_stop` is idempotent (one signal, deadline unchanged) | `test_request_stop_is_idempotent` |
| `request_stop` on exited process does not signal | `test_request_stop_on_exited_process_does_not_signal` |
| `enforce_stop` does nothing before any request | `test_enforce_stop_does_nothing_without_request` |
| `enforce_stop` waits until deadline (inclusive), sends one SIGKILL | `test_enforce_stop_waits_for_deadline_then_sends_sigkill_once` |
| `stoptime=0` escalates immediately | `test_zero_stoptime_escalates_immediately` |
| Custom `stopsignal` used for request, SIGKILL always used for escalation | `test_custom_stopsignal_is_used_for_request_only` |
| Escalation after process exited is not retried | `test_enforce_stop_after_process_exited_is_not_retried` |
| Backend rejects foreign handles | `test_poll_rejects_foreign_handle`, `test_signal_group_rejects_foreign_handle` |
| Never signals a reaped pid | `test_signal_group_never_signals_reaped_process` |
| `ProcessLookupError` race returns False; success returns True; PermissionError propagates | `test_signal_group_returns_false_when_group_disappears`, `test_signal_group_sends_to_process_group`, `test_signal_group_propagates_permission_error` |
| Real spawn: pid, instance name, monotonic start, alive | `tests/integration/test_process_spawn.py::test_spawn_returns_handle_for_running_process`, `test_started_at_uses_injected_clock` |
| Child is session/group leader (`pid == pgrp == sid`) | `test_child_is_session_and_process_group_leader` |
| Exit code captured and cached | `test_poll_returns_exit_code_and_caches_it` |
| Shell features, append mode, parent dir creation | `test_shell_features_output_redirection_creates_parents_and_appends` |
| `NONE` discards large output without blocking | `test_output_none_discards_large_stdout_and_stderr` |
| `cwd`, base env, program env override `os.environ` untouched | `test_workingdir_and_env_merge_with_program_overrides`, `test_default_env_inherits_current_os_environ` |
| `umask` applied in child | `test_umask_is_applied_to_child` |
| Missing command exits 127 (spawn succeeds) | `test_missing_command_exits_127_from_shell_not_spawn_error` |
| Spawn failures raise `ProcessSpawnError` | `test_spawn_failure_for_missing_working_directory`, `test_spawn_failure_for_invalid_output_path` |
| Parent closes output file right after spawn | `test_parent_does_not_keep_output_file_open_after_spawn` |
| SIGTERM kills live process; after reap `signal_group` returns False | `tests/integration/test_process_stop.py::test_signal_group_terminates_live_process_and_then_reports_gone` |
| Graceful handler exits 0 before `stoptime`; no SIGKILL | `test_graceful_process_exits_zero_before_stoptime` |
| SIGTERM-ignoring process stays alive until `stoptime`, then SIGKILL | `test_stubborn_process_is_sigkilled_after_stoptime` |
| `stoptime=0` sends SIGKILL immediately | `test_zero_stoptime_sends_sigkill_immediately` |
| Custom stop signal (SIGUSR1) handler runs and exits 0 | `test_custom_stop_signal_is_sent` |
| Group SIGKILL reaches grandchild | `test_sigkill_of_group_reaches_grandchild` |
| Stop requested after exit is refused | `test_request_stop_after_process_exited_is_refused` |

## Defense questions to be ready for

1. *Why not `shell=False` with a split command?* Config commands are shell
   lines (quotes, pipes, redirections). `/bin/sh -c` handles them; the cost is
   one shell process, removed by `exec` for simple commands.
2. *Why a process group?* Killing only the direct child can orphan its
   children; `killpg` signals the whole tree started by the command.
3. *Why negative exit codes?* `Popen.returncode` is `-signal` when the child
   was killed by a signal; `exitcodes` in config only compare non-negative
   normal exit codes.
4. *How do you avoid zombies?* Every tick/event loop polls every live handle;
   `Popen.poll()` calls `waitpid(pid, WNOHANG)` and reaps exited children.
5. *Why not `time.sleep(stoptime)` before SIGKILL?* That would freeze all other
   processes and clients; instead we store a monotonic deadline and check it on
   each loop tick. Unit tests prove the exact deadline; integration tests prove
   it with real signals.
6. *What if the process dies between `poll()` and `killpg()`?* `killpg` raises
   `ProcessLookupError`; we catch it and report `False`. If it was already
   reaped, we never signal at all (PID reuse protection).
