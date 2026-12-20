"""
Runs bot.py and worker.py in the background with no windows, restarts either
one if it crashes, and writes their output to data/logs/.

Started automatically at Windows login by the "ReelAgent" scheduled task
(see setup in the chat), using the venv pythonw.exe so nothing pops up.
Manual run for testing:  python run_all.py
"""
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import requests
from dotenv import load_dotenv

DIR = Path(__file__).resolve().parent
os.chdir(DIR)
load_dotenv(DIR / ".env")

# Keep the laptop cool and usable: everything Reel Agent starts (bot, worker, ffmpeg, OCR)
# inherits a below-normal priority and is limited to a share of the CPU cores.
CPU_SHARE = float(os.getenv("CPU_SHARE", "0.5"))
try:
    import psutil
    _me = psutil.Process()
    _cores = list(range(psutil.cpu_count() or 1))
    _me.cpu_affinity(_cores[: max(2, int(len(_cores) * CPU_SHARE))])
    if hasattr(psutil, "BELOW_NORMAL_PRIORITY_CLASS"):
        _me.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
except Exception:
    pass  # psutil missing or not allowed: run normally

LOGS = DIR / "data" / "logs"
LOGS.mkdir(parents=True, exist_ok=True)
SCRIPTS = ["bot.py", "worker.py"]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# children run under python.exe with a hidden console, so the ffmpeg/ffprobe they start
# share that hidden console instead of each flashing a new window (pythonw has no console)
_console_python = Path(sys.executable).with_name("python.exe")
PYTHON = str(_console_python) if _console_python.exists() else sys.executable


def log(msg: str) -> None:
    with (LOGS / "supervisor.log").open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")


def telegram(text: str) -> None:
    try:
        requests.post(
            f"https://api.telegram.org/bot{os.environ['BOT_TOKEN']}/sendMessage",
            json={"chat_id": int(os.environ["OWNER_ID"]), "text": text},
            timeout=15,
        )
    except Exception:
        pass  # offline at startup is fine


def start(script: str) -> subprocess.Popen:
    out = (LOGS / f"{Path(script).stem}.log").open("a", encoding="utf-8")
    out.write(f"\n===== started {datetime.now():%Y-%m-%d %H:%M:%S} =====\n")
    out.flush()
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    log(f"starting {script}")
    return subprocess.Popen(
        [PYTHON, "-u", str(DIR / script)],
        cwd=DIR, stdout=out, stderr=subprocess.STDOUT, env=env, creationflags=NO_WINDOW,
    )


def main() -> None:
    procs = {s: start(s) for s in SCRIPTS}
    restarts = {s: 0 for s in SCRIPTS}
    where = "on the server, 24/7" if os.getenv("CLOUD") == "1" else "on this laptop"
    telegram(f"Reel Agent is running {where}. Share reels anytime.")
    try:
        while True:
            time.sleep(10)
            for script, proc in procs.items():
                if proc.poll() is not None:
                    restarts[script] += 1
                    wait = min(300, 10 * restarts[script])  # back off if it keeps crashing
                    log(f"{script} exited with code {proc.returncode}; restart #{restarts[script]} in {wait}s")
                    if restarts[script] == 3:
                        telegram(f"{script} keeps crashing. Check data/logs/{Path(script).stem}.log")
                    time.sleep(wait)
                    procs[script] = start(script)
    finally:
        for proc in procs.values():
            proc.terminate()


if __name__ == "__main__":
    main()
