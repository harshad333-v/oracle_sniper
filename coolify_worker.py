"""Persistent worker entry point for Coolify.

Runs the existing one-shot OCI launcher in bounded windows. With the defaults,
each cycle retries for about four minutes and then waits one minute, giving a
roughly five-minute monitoring cadence. Coolify should run exactly one replica.
"""

import fcntl
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
LOCK_FILE = DATA_DIR / "oracle-sniper.lock"
STOP = False


def stop_handler(_signum, _frame):
    global STOP
    STOP = True


def main():
    global STOP
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    signal.signal(signal.SIGTERM, stop_handler)
    signal.signal(signal.SIGINT, stop_handler)

    # Prevent accidental duplicate workers inside the same persistent volume.
    lock = LOCK_FILE.open("w")
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Another oracle_sniper worker already holds the lock; exiting.", flush=True)
        return 1

    if os.getenv("TELEGRAM_TEST_ONLY", "false").strip().lower() in ("1", "true", "yes", "on"):
        print("Telegram-only test mode enabled; OCI launcher will not run.", flush=True)
        result = subprocess.run([sys.executable, "oracle_sniper.py", "--test-telegram"], check=False)
        print(f"Telegram-only test finished with exit code {result.returncode}.", flush=True)
        return result.returncode

    run_minutes = os.getenv("RUN_MINUTES", "4")
    retry_seconds = os.getenv("RETRY_INTERVAL_SECONDS", "60")
    cooldown = int(os.getenv("COOLDOWN_SECONDS", "60"))

    env = os.environ.copy()
    env["RUN_MINUTES"] = run_minutes
    env["RETRY_INTERVAL_SECONDS"] = retry_seconds
    # The one-shot script should not expect GitHub Actions output files.
    env.pop("GITHUB_OUTPUT", None)
    env.pop("GITHUB_ACTIONS", None)

    print(
        f"Coolify worker started: run window={run_minutes} min, "
        f"retry={retry_seconds}s, cooldown={cooldown}s.",
        flush=True,
    )

    while not STOP:
        started = time.monotonic()
        print("Starting OCI capacity/launch cycle.", flush=True)
        try:
            result = subprocess.run(
                [sys.executable, "oracle_sniper.py"],
                env=env,
                check=False,
            )
            print(f"Launcher cycle finished with exit code {result.returncode}.", flush=True)
        except Exception as exc:
            print(f"Could not start launcher cycle: {type(exc).__name__}.", flush=True)

        elapsed = time.monotonic() - started
        wait_seconds = max(0, cooldown)
        print(f"Next cycle in {wait_seconds}s.", flush=True)
        # Interruptible sleep so Coolify can stop/redeploy the container cleanly.
        deadline = time.monotonic() + wait_seconds
        while not STOP and time.monotonic() < deadline:
            time.sleep(min(1, deadline - time.monotonic()))

    print("Coolify worker stopped.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
