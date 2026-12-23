"""Ignore SIGTERM in both a parent and its child, to test group SIGKILL.

The child deliberately stays in the parent's process group (no new session).
Stopping this program with SIGTERM does nothing; SIGKILL to the process group
must kill both processes.

Prints: ready <parent_pid> <child_pid>
"""

import os
import signal
import subprocess
import sys
import time

signal.signal(signal.SIGTERM, signal.SIG_IGN)

CHILD_CODE = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
child = subprocess.Popen([sys.executable, "-c", CHILD_CODE])
print(f"ready {os.getpid()} {child.pid}", flush=True)

try:
    while True:
        time.sleep(0.05)
finally:
    if child.poll() is None:
        child.kill()
