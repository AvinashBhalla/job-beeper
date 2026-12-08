"""Run the API and optional first-party auth service in one container."""

import os
import signal
import subprocess
import sys
import time
from urllib.request import urlopen


processes: list[subprocess.Popen] = []


def stop_children(signum, _frame):
    raise SystemExit(128 + signum)


for sig in (signal.SIGTERM, signal.SIGINT):
    signal.signal(sig, stop_children)


def stop_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=2)


try:
    if os.getenv("JOB_BEEPER_AUTH_BACKEND", "").strip().casefold() == "better-auth":
        auth = subprocess.Popen(["node", "/app/auth-better/server.mjs"])
        processes.append(auth)
        deadline = time.monotonic() + 60
        health_url = "http://127.0.0.1:8002/__health"
        while time.monotonic() < deadline:
            if auth.poll() is not None:
                raise RuntimeError("Better Auth exited during startup.")
            try:
                with urlopen(health_url, timeout=1) as response:
                    if response.status == 200:
                        break
            except Exception:
                time.sleep(0.2)
        else:
            raise RuntimeError("Better Auth did not become ready within 60 seconds.")

    app = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "v2.radar:app", "--host", "0.0.0.0", "--port", "8000"]
    )
    processes.append(app)
    raise SystemExit(app.wait())
finally:
    for child in reversed(processes):
        stop_process(child)
