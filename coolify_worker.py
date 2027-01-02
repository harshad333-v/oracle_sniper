"""Persistent worker entry point for Coolify.

Runs the existing one-shot OCI launcher in bounded windows. With the defaults,
each cycle retries for about four minutes and then waits one minute, giving a
roughly five-minute monitoring cadence. Coolify should run exactly one replica.
"""

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
LOCK_FILE = DATA_DIR / "oracle-sniper.lock"
STOP = False
PROGRESS_FILE = DATA_DIR / "oracle-sniper-progress.json"
PROGRESS_INTERVAL = int(os.getenv("PROGRESS_INTERVAL_SECONDS", "3600"))


def load_progress():
    try:
        with PROGRESS_FILE.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError, TypeError):
        return {"attempts": 0, "latest_status": "Worker started; waiting for first launch attempt"}


def send_hourly_progress(started_at):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("Hourly Telegram progress skipped: Telegram credentials are not configured.", flush=True)
        return False
    progress = load_progress()
    attempts = int(progress.get("attempts", 0))
    latest = progress.get("latest_status", "No launch result recorded yet")
    elapsed_hours = max(0, int((time.time() - started_at) // 3600))
    message = (
        "Phoenix Oracle Sniper — 1-hour progress\n\n"
        f"Elapsed: {elapsed_hours} hour(s)\n"
        f"Total launch attempts: {attempts}\n"
        f"Latest status: {latest}\n"
        "Monitoring Phoenix Always Free A1 configurations; no paid fallback."
    )
    request = Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=urlencode({"chat_id": chat_id, "text": message}).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=20) as response:
            if response.status != 200:
                raise RuntimeError(f"Telegram HTTP status {response.status}")
        print("Hourly Telegram progress reminder sent.", flush=True)
        return True
    except Exception as exc:
        print(f"Hourly Telegram progress failed: {type(exc).__name__}.", flush=True)
        return False


def initialize_progress():
    if not PROGRESS_FILE.exists():
        PROGRESS_FILE.write_text(
            json.dumps({"attempts": 0, "latest_status": "Worker started; waiting for first launch attempt"}),
            encoding="utf-8",
        )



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

    initialize_progress()
    worker_started_at = time.time()
    next_progress_at = worker_started_at + PROGRESS_INTERVAL

    run_minutes = os.getenv("RUN_MINUTES", "4")
    retry_seconds = os.getenv("RETRY_INTERVAL_SECONDS", "60")
    cooldown = int(os.getenv("COOLDOWN_SECONDS", "300"))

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
            now = time.time()
            if now >= next_progress_at:
                if send_hourly_progress(worker_started_at):
                    next_progress_at = time.time() + PROGRESS_INTERVAL
                else:
                    next_progress_at = time.time() + min(300, PROGRESS_INTERVAL)
            time.sleep(min(1, deadline - time.monotonic()))

    print("Coolify worker stopped.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
