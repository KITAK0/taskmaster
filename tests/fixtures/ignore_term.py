"""Ignore SIGTERM, announce readiness on stdout, and wait to be SIGKILLed."""

import signal
import time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("ready", flush=True)

while True:
    time.sleep(0.05)
