# Taskmaster Roadmap

This roadmap is written for learning, not just for shipping. Each phase has a small scope, the Python/Unix concepts you will learn, concrete steps, tests, and a definition of done.
Check off boxes as you go. You can commit after every completed phase.

## How to work through this

**Don't start from a template or a framework.** Copying a finished supervisor teaches you very little and makes the defense hard.
Write a minimal skeleton yourself and grow it phase by phase. Templates are fine for things you already understand (e.g. `pyproject.toml` boilerplate); they are a bad idea for the parts you are being graded on.

Practical habits:

1. **Spike first.** Before using an unfamiliar API (`subprocess.Popen`, `selectors`, `signal.set_wakeup_fd`, `os.fork`), write a 20-line throwaway script in `/tmp` to see how it actually behaves. Then delete it and write the real thing.
2. **Tests as a thinking tool.** For each phase, write a couple of failing tests first for the behaviour you are unsure about, then make them pass. You do not need to be a TDD purist.
3. **Explain-why in commits.** Commit messages should say *why* something is needed (e.g. "restart killed jobs only after starttime elapses"), not just "add supervisor".
4. **Keep a learning log.** A few lines in a `NOTES.md` (or commit body) about each bug you hit: what you expected, what happened, why. This is gold during the defense.
5. **Small phases, working state.** Never leave the project unable to run for long. Finish a phase, run the full test suite, commit.
6. **Read official docs first** — Python docs for `subprocess`, `signal`, `selectors`, `socket`, `os.fork`, `logging`, `readline` — and use Supervisor only to check behaviour ("when in doubt, do it like supervisor does"), not as code to copy.

Python concepts by phase:
P0 modules/packaging/pytest · P1 dataclasses/typing/exceptions · P2 subprocess/signals/process groups · P3 state machines/monotonic time · P4 readline/logging/atomic reload · P5 UNIX sockets/JSON framing/`selectors`/daemonizing · P6 hardening and observability.

---

## Architecture decisions and trade-offs

These are the choices baked into the README. You should be able to defend each one and name its cost.

### D1. Single-threaded event loop (`selectors`) instead of threads or asyncio

- **Why:** a supervisor mostly waits on three things: a timer, a signal, or a socket. One thread with `selectors` makes "who owns process state?" trivial — there is no lock and no race between a client request and a monitoring tick. `asyncio` would work but hides too much while you are still learning.
- **Trade-off:** you must design commands as asynchronous state changes rather than calling `time.sleep()` inside a handler. A slow `stop` (waiting `stoptime` seconds) must not freeze status requests for other clients.
- **Key mechanics:** register the listening socket and a non-blocking *wakeup pipe* (`signal.set_wakeup_fd`). `SIGCHLD`, `SIGHUP`, `SIGTERM`, `SIGINT` handlers just write a byte into the pipe, waking `selector.select(timeout)`. Compute the `timeout` from the nearest pending deadline (`starttime`, `stoptime`, backoff retry) so timers do not need threads.

### D2. UNIX domain socket + newline-delimited JSON (NDJSON)

- **Why:** local only, no ports to conflict, and filesystem permissions (socket in a user-owned directory, mode `0600`) provide authentication for free. One JSON object per line is trivial to parse, log, and test with `socat`/`nc -U`.
- **Trade-off:** cannot control a daemon on another machine (not required). Framing requires a small per-connection buffer: TCP/UNIX streams do not preserve message boundaries, so accumulate bytes until `\n` and handle partial reads. JSON escapes embedded newlines, so payloads stay one line.
- **Alternatives:** length-prefixed binary/JSON framing (more robust, less debuggable); HTTP over TCP (heavier, needs auth).

### D3. YAML config via PyYAML, parsed into typed dataclasses

- **Why:** matches the subject example, is human-editable, and PyYAML is explicitly permitted for config parsing. Dataclasses give one canonical validated object that both launch and reload-compare use.
- **Trade-off:** adds one runtime dependency and YAML has sharp edges. In particular **PyYAML implements YAML 1.1**, where `umask: 022` is parsed as an octal integer (good here) but `umask: 0o22` is a string, and unquoted `on`/`yes` are booleans. Write explicit tests for these and normalize `umask` (accept int or a string of octal digits, reject values outside `0..0o777`). Also reject unknown keys instead of silently ignoring typos.
- **Alternative:** TOML via stdlib `tomllib` (no dependency, strict types, but 3.11+ and no YAML look).

### D4. Launch commands through `/bin/sh -c` in their own process group

- **Why:** config commands are shell strings (`"cmd": "python3 -m http.server 8000"`, redirections, `&&`). Running in a new session/process group (`start_new_session=True`) means `stop` reaches shell children and grandchildren, not only the direct child.
- **Trade-off:** signalling the group can hit helper processes you did not name; group signalling after the leader has exited has PID-reuse risk, so always `poll()`/reap before signalling and only signal groups owned by an active instance. Shell startup adds one process; the shell may `exec` the final command (usually fine).
- **Mechanics:** pass `cwd`, `env`, `umask` (Python 3.9+ supports `umask` in `Popen`) directly to `subprocess.Popen`; do **not** use `preexec_fn` (unsafe, especially if threads ever appear). Use `os.killpg(pid, sig)`.

### D5. Separate policy from OS calls

- **Why:** the rules (states, retries, `starttime`, `autorestart`) are where bugs live and where tests are painful if every test spawns processes and sleeps. Put them in `Supervisor`/state machine code that talks to:
  - a `Clock` (`monotonic()`, `now()`),
  - a `ProcessBackend` (`spawn(config) -> ProcessHandle`, `signal(handle, sig)`, `poll(handle)`).
- Unit tests inject `FakeClock` and `FakeProcessBackend` and drive time forward instantly. Real `SubprocessBackend` is covered by integration tests. This is also how you can explain every transition deterministically at the defense.

### D6. Daemonize first, and keep `--foreground`

- **Why:** the bonus asks for a daemon. Parse and validate the config **before** forking so errors still reach the terminal. Then double-fork (`fork` -> parent exits, `setsid`, `fork` again), redirect stdin/stdout/stderr to `/dev/null`, resolve all relative paths to absolute before any `chdir` (simplest: do not `chdir` at all), then write the pidfile after the final fork. Do all of this before creating threads/sockets. `--foreground` runs the exact same loop without forking — mandatory for tests and day-to-day debugging.
- **Trade-off:** after detaching, startup failures (e.g. socket bind error) are invisible to the caller unless logged. Optional polish: a readiness pipe from the final child to the original parent, or have the client retry connecting for ~1s. Remove a stale socket file only if it is a socket and no daemon answers on it.
- **Bonus scope:** pidfile removed on clean shutdown; `SIGHUP` reload, `SIGTERM`/`SIGINT` graceful shutdown.

### D7. Logging with stdlib `logging`; child output by file descriptor inheritance

- **Why:** the daemon logger gives levels, timestamps, and a single place to enforce format; child stdout/stderr is simpler and cheaper to wire as `Popen(stdout=open(path, "ab"))` or `DEVNULL` than piping and copying bytes in the event loop (no deadlock risk from full pipe buffers, no busy loop on chatty children). Close the parent's copy of the file object after `Popen` returns; the child keeps its own descriptor.
- **Trade-off:** you cannot inspect child output in-process or add rotation easily; child log files are append-only. Log file writes from the daemon itself can be line-buffered/flushed on each event — events are low volume.

### D8. Reload = parse + validate + diff by config value

- **Why:** comparing canonical `ProgramConfig` dataclasses (with normalized defaults) tells you exactly which programs changed. Rebuilding a new config first guarantees atomicity: any error aborts the reload before anything is touched. `numprocs` change counts as a change of that program. Keep process state for unchanged programs in a dict keyed by program name.
- **Trade-off:** explicitly document that daemon-level `socket` and `pidfile` cannot change on reload; `logfile` can be reconfigured. Decide and test what happens to programs removed while running vs `FATAL`.

---

## Phase 0 — Setup and a tiny baseline

**Goal:** an installable package with tooling, no behaviour yet.

- [x] `pyproject.toml` (setuptools or hatchling) with runtime dep `PyYAML`, dev deps `pytest`, `ruff`; console scripts `taskmaster = taskmaster.cli:main` and `taskmasterctl = taskmaster.ctl:main`.
- [x] Package skeleton under `taskmaster/` and `tests/`; `python -m taskmaster --version` works.
- [x] `ruff check .` and `ruff format --check .` pass; `pytest` collects and runs one trivial test.
- [x] Make a throwaway spike in `/tmp` to check `subprocess.Popen(["/bin/sh", "-c", "sleep 5"], start_new_session=True)` and killing its group.

**Done when:** fresh venv, `pip install -e ".[dev]"`, `pytest` green.

---

## Phase 1 — Config model and validation

**Learn:** dataclasses, `frozen=True`/`slots`, `typing`, custom exceptions, `pathlib`, enum, writing helpful error messages.

- [x] Define `DaemonConfig`, `ProgramConfig`, `Autorestart` enum. Normalize defaults in one place (`__post_init__` or factories).
- [x] Parse YAML with `yaml.safe_load`. Reject non-mapping root, unknown keys, missing `cmd`, bad enum values, negative numbers, unknown signal names (validate against `signal.Signals`), `numprocs < 1`.
- [x] Normalize: `exitcodes` scalar -> list; `env` scalar values -> `str`; `umask` octal int or string -> int in `0..0o777`; relative paths resolved relative to the **config file's directory** (as documented in README; an explicit `workingdir: .` means the config dir); `stopsignal: "TERM"` -> `signal.SIGTERM` while keeping the original name for status/logs.
- [x] Distinct exception type carrying file/field context; catch it in CLI to print `config error: programs.web.starttime: must be >= 0`.
- [x] Tests for the YAML gotchas above, default values, every validation failure, and one valid full example config (`examples/taskmaster.yml`).

**Done when:** unit tests cover all fields and failure modes; no OS/process code exists yet.

---

## Phase 2 — Process lifecycle (foreground, manual, no policy yet)

**Learn:** `subprocess.Popen`, file descriptors, `os.killpg`, `poll()`, signals, zombie reaping.

- [x] `ProcessHandle` / `SubprocessBackend`: spawn with `cwd`, `env` (daemon env merged with program env), `umask`, `stdin=DEVNULL`, stdout/stderr to `DEVNULL` or appended files, `start_new_session=True`, `close_fds=True`.
- [x] Record pid, monotonic start time, instance name (`web_00`).
- [x] `poll()` via `Popen.poll()` to detect exits and capture exit code. (Do not mix a global `os.waitpid(-1)` with `Popen.poll()` — they would steal each other's children. If you prefer raw `os.fork`/`exec`, commit to that and use `waitpid(-1, WNOHANG)`; `Popen` is less error-prone for a first version.)
- [x] Stop: send `stopsignal` with `os.killpg`, wait `stoptime`, then `SIGKILL` the group. Do not block the main loop while waiting — record a deadline and let the loop check it.
- [x] Integration tests with fixtures: `sleep`, a script that traps `TERM` and exits after a short delay, a script that ignores `TERM` (must be `SIGKILL`ed after `stoptime`), a spawner that starts a grandchild (verify group kill reaches it), a `0` `stoptime` border case.

**Done when:** you can start and stop a single process from a test, including stubborn ones and process trees.

> Explanations, edge cases, and the full test map for this phase:
> [docs/phase-2-process-lifecycle.md](docs/phase-2-process-lifecycle.md).

---

## Phase 3 — Supervision policy and state machine

**Learn:** explicit state machines, monotonic clocks, dependency injection, reasoning about edge cases.

- [ ] Implement states and transitions in `Supervisor` using injected `Clock` + `ProcessBackend`:
  - `STOPPED -> STARTING` on start request / autostart.
  - `STARTING -> RUNNING` when alive for `starttime`; reset retry counter.
  - `STARTING -> BACKOFF -> STARTING` on early exit; after `startretries` failed starts -> `FATAL`.
  - `RUNNING -> STOPPED` on expected exit with `unexpected` policy, or any exit with `never`; restart per `always`/`unexpected`, going through `STARTING` so crash loops are still bounded.
  - user stop: `STOPPING -> STOPPED` and never auto-restart.
  - backoff length: pick a simple fixed value (e.g. 1s) or small exponential capped; document it.
- [ ] `numprocs`: expand a program into instances; `start/stop/restart` act on all instances (plus optional instance target if cheap).
- [ ] Global shutdown: stop accepting new starts, send stop to all, wait with deadlines, force `SIGKILL`, exit when all reaped.
- [ ] Unit tests (FakeClock/FakeBackend): every transition, `startretries=0`, `autorestart=never`, expected exit code, stop-during-starting, stop-during-backoff, `starttime=0`, double start idempotence, daemon not signalling already-exited pids.

**Done when:** fake-backend tests cover the transition table; integration tests confirm two key scenarios (kill -9 child -> restarted; crash loop -> `FATAL` after retries).

---

## Phase 4 — Foreground control shell, reload, logging

**Learn:** `readline` API, `logging` handlers, atomic update patterns, diffing configs.

- [ ] Wire a `Supervisor` run loop (poll ticks + deadlines) into a foreground REPL with `input()` + `readline` history/completion (`readline.set_completer`, save `~/.taskmaster_history`).
- [ ] Commands implemented against the in-process supervisor: `status [prog]`, `start <prog>`, `stop <prog>`, `restart <prog>`, `reload`, `shutdown`, `help`, `exit`.
- [ ] `reload` command + `SIGHUP` handler: parse+validate new file, on error log and keep old; on success diff programs:
  - unchanged: do nothing (test asserts same pid!);
  - changed: stop old instances, start new if `autostart`;
  - removed: stop instances;
  - added: create and start if `autostart`;
  - switch `logfile` handler if changed; warn+ignore `socket`/`pidfile` changes.
- [ ] Daemon logger to `logfile`: start, stop, restart, unexpected exit with code, retry/backoff, fatal, reload start/ok/error, shutdown.
- [ ] Tests: reload preserves unchanged pid; changed program restarts; removed program stops; invalid reload leaves everything running; log file contains expected events.

**Done when:** you can run a config in the foreground, type commands, edit the file, reload, and see pids of untouched jobs stay the same.

---

## Phase 5 — Bonus: daemon + client over UNIX socket

**Learn:** `os.fork`/`setsid`/double fork, pidfiles, AF_UNIX sockets, non-blocking I/O, framing partial reads/writes, `selectors`, signal wakeup pipe, JSON protocol design.

- [ ] Design `protocol.py`: one JSON object per line; request `{"v":1,"cmd":"status","args":["web"]}`; response `{"ok":true,"data":...}` or `{"ok":false,"error":"..."}`. Version field for future-proofing.
- [ ] `server.py`: `AF_UNIX`, `SOCK_STREAM`, remove stale socket safely, `bind`, `chmod 0600`, `listen`, set non-blocking. Accept multiple clients; per-connection input buffer; decode multiple/partial lines; write handling with buffered output (handle `BrokenPipeError`, client disconnects).
- [ ] Integrate with event loop: register socket + self-pipe (`signal.set_wakeup_fd`). `SIGCHLD` wakes loop to poll; `SIGHUP` sets reload flag; `SIGTERM`/`SIGINT` set shutdown flag. Compute `select` timeout from nearest deadline (cap at e.g. 0.5s as a safety net).
- [ ] Commands over the socket map to the same `Supervisor` API as Phase 4. Make long operations non-blocking: `stop`/`restart`/`reload`/`shutdown` record a pending request, kick the state machine, and send the reply when the state machine finishes (or after a bounded timeout). `status` replies immediately. Multiple clients can be connected; a `shutdown` replies first and exits when children are reaped.
- [ ] Daemonize in `cli.py`: validate config in parent (so terminal shows errors), double fork, `setsid`, redirect stdio to `/dev/null`, absolute paths resolved earlier, write pidfile, start server; clean up socket + pidfile on exit. `--foreground` skips forking and pidfile? (Decide: foreground can still write pidfile optionally; simpler: no pidfile in foreground.)
- [ ] `taskmasterctl`: argparse (`-s socket`, optional single command), connect, send, print formatted response, exit code 0/1. Interactive mode uses `readline` completion for commands and program names (fetch program names via `status` or a `list` request). Clear error if socket missing/refused ("is the daemon running?").
- [ ] Tests:
  - protocol codec unit tests (partial frames, multiple frames, invalid JSON reply);
  - integration: start daemon with `--foreground` in a thread/process? Prefer starting it as a real subprocess with a temp socket; run `taskmasterctl status/stop/restart/reload/shutdown`; verify exit codes and socket/pidfile cleanup;
  - daemonize test: launch detached daemon, poll for pidfile/socket with timeout, connect, `shutdown`, assert process gone, pidfile/socket removed;
  - concurrency test: two clients, one issues a slow `stop` (stoptime 2s), the other gets `status` promptly.
- [ ] 42 defense: verify `--foreground` still demonstrates mandatory behaviour, and daemon+ctl demonstrates the bonus.

**Done when:** `taskmaster -c ...` detaches cleanly, `taskmasterctl` controls it from another terminal, and full test suite is green.

---

## Phase 6 — Hardening, defense preparation, documentation

**Learn:** adversarial testing, resource-leak hunting, writing down limitations honestly.

- [ ] Stress fixtures:
  - chatty process writing megabytes to stdout/stderr (must not block or eat CPU);
  - process that never starts correctly / exits instantly (hits `FATAL` at the right time, logs readable, no zombie);
  - process that spawns children and ignores stop signal (group `SIGKILL` works);
  - config with 20+ instances and reload churn;
  - client disconnects mid-request; malformed JSON; very long line (cap request size, e.g. 1 MiB, and close).
- [ ] Check for leaks: file descriptors (`ls /proc/<pid>/fd` before/after child restarts), zombies (`ps`), stale socket, stale pidfile, orphan child processes after daemon kill.
- [ ] Failure modes: logfile not writable, workingdir missing, command not found (`/bin/sh -c` exits 127), socket path too long (> ~104 chars), two daemons same socket, daemon killed with `SIGKILL` (stale pidfile/socket handling on next start).
- [ ] `ruff`, full `pytest`, and a manual demo script `scripts/demo.sh` (optional) that starts a few programs and shows off status/reload/shutdown.
- [ ] Update README with final actual behaviour and any limitations; add the 42 `author` file; final commit.
- [ ] Rehearse the defense: explain architecture diagram, run each feature live, show one unit test and one integration test, and explain two trade-offs (D1/D2/D4/D5).

**Done when:** all adversarial cases behave sanely, docs match reality, and you can demo every mandatory feature plus the daemon/client bonus without notes.

---

## Testing strategy

- **Pyramid:** many fast unit tests (config, state machine with fakes, protocol codec) + fewer integration tests (real processes, real socket, real signals).
- **No flaky sleeps:** use a `wait_until(predicate, timeout=5)` helper that polls at 20–50ms. For real time-dependent behaviour (`starttime=0.5`), keep values small but not razor-thin.
- **Failures should be diagnosable:** in integration tests, capture daemon stderr/logfile and include the tail in assertion messages.
- **Fixtures:** small Python/shell scripts under `tests/fixtures/` with clear names: `exit_after.py`, `ignore_term.py`, `spawn_child.py`, `chatty.py`, `crash_loop.py`. Each integration test uses `tmp_path` for logs/sockets/pidfiles.
- **Mark slow/OS tests** with `@pytest.mark.integration` and register the marker in `pyproject.toml`.

## Stretch bonuses (only after Phase 6)

- Privilege de-escalation on launch (`setuid`/`setgid`/`initgroups`; requires root to test).
- Attach/detach to a supervised process's console (pty + relay; substantially harder, like tmux).
- Alerts via syslog/HTTP on `FATAL` or restart storms.
- Log rotation or `stdout: AUTO` inheriting daemon stdout.
- Config include files or environment interpolation in `env`.
