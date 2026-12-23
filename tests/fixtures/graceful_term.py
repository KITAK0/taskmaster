"""Exit cleanly after SIGTERM, optionally after a short delay.

Usage: graceful_term.py [delay_seconds]

Prints "ready" once the handler is installed, so tests can wait for readiness
before sending SIGTERM instead of racing against interpreter startup.
"""

import signal
import sys
import time

delay = float(sys.argv[1]) if len(sys.argv) > 1 else 0.1


def handle_term(signum, frame):
    print("got-term", flush=True)
    time.sleep(delay)
    sys.exit(0)


signal.signal(signal.SIGTERM, handle_term)
print("ready", flush=True)

while True:
    time.sleep(0.05)
