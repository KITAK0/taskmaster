# Taskmaster

A job control daemon in the spirit of [supervisord](http://supervisord.org/), written in Python for the 42 Taskmaster project.
It starts and supervises long-running programs from a YAML configuration file, restarts them according to policy, logs what happens, and lets you control everything from a shell.

> **Status:** Phase 2 complete — configuration loading/validation (`taskmaster.config`, `taskmaster.model`) and the OS process layer (`taskmaster.process`: spawn, poll, group signals, non-blocking SIGTERM → SIGKILL escalation) are implemented and tested. `taskmaster -c FILE` still only validates the configuration; supervision policy and the daemon arrive in later phases. See [ROADMAP.md](ROADMAP.md).
> The CLI usage below describes the target behaviour.
> Learning notes for the current phase: [docs/phase-2-process-lifecycle.md](docs/phase-2-process-lifecycle.md).

## Features

### Mandatory part

- Load a YAML configuration file describing programs to supervise.
- Start each program as a child process, keep it alive, and know accurately whether it is alive or dead.
- Reload configuration **at runtime** (`SIGHUP` or `reload` command) without touching programs whose config did not change.
- Log lifecycle events to a local file (started, stopped, restarted, died unexpectedly, reloaded, ...).
- Interactive control shell with line editing, history and completion (`readline`).
- Per-program settings: command, number of processes, autostart, restart policy, expected exit codes,
  start time, start retries, stop signal, stop timeout, stdout/stderr handling, environment, working directory, umask.
- Control shell commands: `status`, `start`, `stop`, `restart`, `reload`, `shutdown` (plus `help`, `exit`).

### Bonus part

- **Client/server architecture (daemon + control client)** — the main bonus we are targeting:
  - `taskmaster` runs as a real UNIX daemon (double fork, `setsid`, pidfile, detached stdio).
  - `taskmasterctl` is a lightweight client that opens a `readline` shell and talks to the daemon over a UNIX domain socket.
  - `--foreground` mode runs the same daemon loop in the foreground for development, debugging and tests.

### Non-goals (for now)

- Privilege de-escalation (would need root), console attach/detach, log rotation, remote TCP control, Windows.
- Runtime dependencies are stdlib only, except **PyYAML** for config parsing, which the subject explicitly allows.

## Architecture

```
+----------------------+        newline-delimited JSON         +-----------------------------+
| taskmasterctl        |  <---------------------------------->  | taskmaster daemon            |
| readline shell       |        AF_UNIX stream socket           | single-threaded event loop   |
| status/start/stop... |                                        |  - selectors loop            |
+----------------------+                                        |  - config + reload (SIGHUP)  |
                                                                |  - supervisor state machine  |
                                                                |  - process launcher/reaper   |
                                                                |  - file logger               |
                                                                +--------------+--------------+
                                                                               | fork/exec, signals,
                                                                               | waitpid / poll
                                                                     +---------v---------+
                                                                     | supervised jobs   |
                                                                     | (process groups)  |
                                                                     +-------------------+
```

Design decisions and their trade-offs are explained in [ROADMAP.md](ROADMAP.md#architecture-decisions-and-trade-offs).

## Installation (development)

Requires Python 3.11+ on Linux or macOS.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

`.[dev]` installs PyYAML at runtime plus `pytest` and `ruff` for development.

## Configuration

Example `taskmaster.yml`:

```yaml
daemon:
  logfile: ./logs/taskmaster.log
  pidfile: ./tmp/taskmaster.pid
  socket: ./tmp/taskmaster.sock

programs:
  web:
    cmd: "python3 -m http.server 8000"
    numprocs: 1
    autostart: true
    autorestart: unexpected
    exitcodes: [0]
    startretries: 3
    starttime: 2
    stopsignal: TERM
    stoptime: 5
    workingdir: .
    umask: 022
    stdout: ./logs/web.stdout.log
    stderr: ./logs/web.stderr.log
    env:
      PYTHONUNBUFFERED: "1"

  worker:
    cmd: "./scripts/worker.sh"
    numprocs: 2
    autostart: false
    autorestart: always
    exitcodes: [0, 2]
    startretries: 3
    starttime: 5
    stopsignal: USR1
    stoptime: 10
    stdout: NONE
    stderr: NONE
```

### Daemon options

| Key       | Type   | Default                                     | Meaning                                      |
|-----------|--------|---------------------------------------------|----------------------------------------------|
| `logfile` | path   | `./taskmaster.log`                          | Daemon event log (created/appended).         |
| `pidfile` | path   | `$XDG_RUNTIME_DIR/taskmaster.pid` or `/tmp/taskmaster-<uid>.pid` | Pid of the daemon process.     |
| `socket`  | path   | `$XDG_RUNTIME_DIR/taskmaster.sock` or `/tmp/taskmaster-<uid>.sock` | Control socket.      |

### Program options

| Key            | Type                         | Default       | Meaning |
|----------------|------------------------------|---------------|---------|
| `cmd`          | string (required)            | —             | Command line, run through `/bin/sh -c`. |
| `numprocs`     | int >= 1                     | `1`           | Number of identical processes to supervise (`worker_00`, `worker_01`, ...). |
| `autostart`    | bool                         | `true`        | Start at daemon launch / reload. |
| `autorestart`  | `always` \| `never` \| `unexpected` | `unexpected` | When to restart after the process exits on its own. |
| `exitcodes`    | int or list of ints          | `[0]`         | Exit codes considered "expected". |
| `startretries` | int >= 0                     | `3`           | Attempts allowed before giving up (`FATAL`). |
| `starttime`    | number (seconds) >= 0        | `1`           | Must stay alive this long to count as successfully started. |
| `stopsignal`   | signal name                  | `TERM`        | Signal sent to ask the process to stop gracefully. Accepts names with or without the `SIG` prefix, case-insensitive (`TERM`, `SIGTERM`, `usr1`). |
| `stoptime`     | number (seconds) >= 0        | `10`          | Wait after `stopsignal` before sending `SIGKILL`. |
| `stdout`       | `NONE` or path               | `NONE`        | Discard or append child stdout to a file. |
| `stderr`       | `NONE` or path               | `NONE`        | Discard or append child stderr to a file. |
| `env`          | mapping string -> scalar     | `{}`          | Extra environment variables on top of the daemon's environment. Scalar values are stored as strings. |
| `workingdir`   | path                         | daemon's cwd  | Working directory for the child. Must exist when the process starts. |
| `umask`        | octal int with leading zero  | `022`         | File creation mask for the child. Accepts `022` (YAML octal int), `"022"`, or `0o22`; valid range `000`–`777`. |

Config parsing is strict: unknown keys, wrong types, invalid signals and bad values are reported with a useful error message, and a bad reload never replaces the running config.
Relative paths in the file (`logfile`, `pidfile`, `socket`, `stdout`, `stderr`, `workingdir`) are resolved from the configuration file's directory.
`env` values may be strings, numbers, or booleans and are converted with `str()`; `env: null` means an empty environment block. Program names may contain letters, digits, `_` and `-` (not starting with `-`).

## Usage

Target commands after installation:

```bash
# Start the daemon (bonus mode)
taskmaster -c taskmaster.yml

# Run in the foreground for debugging
taskmaster -c taskmaster.yml --foreground

# Control it from another terminal
taskmasterctl -s ./tmp/taskmaster.sock
taskmasterctl -s ./tmp/taskmaster.sock status
taskmasterctl -s ./tmp/taskmaster.sock restart web

# Or talk to the shell interactively
$ taskmasterctl -s ./tmp/taskmaster.sock
taskmaster> status
taskmaster> stop worker
taskmaster> reload
taskmaster> shutdown
```

Without installing console scripts, the same entry points work as modules:

```bash
python -m taskmaster -c taskmaster.yml
python -m taskmaster.ctl -s ./tmp/taskmaster.sock
```

### Control shell commands

| Command               | Effect |
|-----------------------|--------|
| `status [program]`    | Show state, pid and uptime for all instances, or one program. |
| `start <program>`     | Start all stopped instances of a program (resets `FATAL`). |
| `stop <program>`      | Gracefully stop instances and suppress autorestart. |
| `restart <program>`   | Stop then start a program. |
| `reload`              | Re-read the config file and apply the diff (same as `SIGHUP`). |
| `shutdown`            | Stop all programs and exit the daemon. |
| `exit` / Ctrl-D       | Close the client shell only; the daemon keeps running. |
| `help`                | Command summary. |

### Behaviour rules

- **States:** `STOPPED`, `STARTING`, `RUNNING`, `BACKOFF`, `STOPPING`, `FATAL`.
- **Start:** a new process is `STARTING`. If it stays alive for `starttime` seconds it becomes `RUNNING` and the retry counter resets. If it dies sooner, that is a failed start: wait a short backoff and retry, up to `startretries`; then mark it `FATAL`.
- **Unexpected vs expected exit:** an exit code is expected if it is listed in `exitcodes`.
  - `autorestart: unexpected` restarts only on unexpected exits.
  - `autorestart: always` restarts on any self-exit.
  - `autorestart: never` never restarts on self-exit.
  - A program stopped by the user is **never** restarted, regardless of policy.
- **Stop:** send `stopsignal` to the process group, wait up to `stoptime`, then send `SIGKILL` to the group.
- **Reload:** if the new file is invalid, log the error and keep the old config. Otherwise:
  - unchanged programs are left completely alone (same processes, same pids);
  - changed programs are stopped and restarted with the new settings;
  - removed programs are stopped;
  - new programs are created and started if `autostart` is true.
  - Daemon-level `socket` and `pidfile` changes require a restart of the daemon; `logfile` is switched live.
- **Offline clients:** `taskmasterctl` exits with a clear message when the socket does not exist or the daemon does not answer.

## Logging

- Daemon events go to `logfile` with timestamps and the program/instance name where relevant.
- Child `stdout`/`stderr`: `NONE` discards it (`/dev/null`); a path appends to that file (parents created if needed).
- Child output never goes to the control shell or the daemon's terminal.

## Development

```bash
ruff check .
ruff format --check .
pytest                 # unit + integration tests
pytest -m integration  # only tests that spawn real processes/sockets
```

Testing strategy (details in [ROADMAP.md](ROADMAP.md#testing-strategy)):

- **Unit tests** for config parsing/validation and for the pure state machine using a fake clock and fake process backend — fast and deterministic.
- **Integration tests** with real short-lived helper scripts: crash loops, ignored `SIGTERM`, heavy output, reload preservation, daemon + client over a temporary socket.
- No `time.sleep`-based assertions; poll with a timeout helper instead.

## Repository layout

Implemented so far:

```
taskmaster/
  __init__.py        # package version
  __main__.py        # `python -m taskmaster` entry point
  cli.py             # argument parsing + config validation (daemon wiring in later phases)
  config.py          # YAML loading, strict validation, normalization
  model.py           # DaemonConfig, ProgramConfig, Autorestart, TaskmasterConfig
  process.py         # spawn, poll, signals, ManagedProcess stop timer
  ctl.py             # taskmasterctl placeholder (readline shell in Phase 5)
tests/
  test_smoke.py
  fakes.py           # FakeBackend / FakeHandle for deterministic unit tests
  helpers.py         # polling/timeout helpers, python_cmd, running_process
  unit/test_config.py
  unit/test_cli.py
  unit/test_process.py
  integration/test_process_spawn.py
  integration/test_process_stop.py
  fixtures/          # graceful_term.py, ignore_term.py, spawn_child.py
examples/
  taskmaster.yml
docs/
  phase-2-process-lifecycle.md
```

Planned in later phases:

```
taskmaster/
  daemon.py          # double-fork, pidfile, signal wakeup, event loop
  supervisor.py      # state machine: start/stop/restart/reload policy
  logging_setup.py   # daemon logger configuration
  protocol.py        # NDJSON request/response codec (shared with client)
  server.py          # AF_UNIX socket server integration with event loop
  ctl.py             # full taskmasterctl client + readline shell
```

## 42 notes

- Remember the `author` file required at the repository root before submission.
- External libraries are only used for YAML parsing and `readline` (stdlib); the bonus socket code is stdlib.
- During defense, demonstrate both daemon mode and `--foreground` mode, plus config reload preserving unchanged pids.

## License

No license specified (42 school project).
