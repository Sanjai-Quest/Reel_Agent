"""
Guests: people the owner lets use the bot for "reel in, notes out".

A guest's reels are processed like the owner's, but the result goes to the guest's own chat and is saved under
data/guests/<user id>/, never in the owner's library, plan, reminders or study plans. Guest notes are written for
a general viewer, not from the owner's /me profile. Each guest gets GUEST_DAILY reels a day (default 10), so a
few friends can't use up the Groq limits or get the spare Instagram account flagged.
"""
import json
import os
from datetime import date, datetime
from pathlib import Path

DATA = Path("data")
GUESTS_FILE = DATA / "guests.json"
GUEST_DIR = DATA / "guests"
DAILY = int(os.getenv("GUEST_DAILY", "10"))

GUEST_ME = ("The viewer is a general audience member, not a specific person. In for_you, give advice any "
            "student or early-career person could use; don't assume their projects, name or goals.")


def load() -> dict:
    try:
        return json.loads(GUESTS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save(guests: dict) -> None:
    DATA.mkdir(exist_ok=True)
    GUESTS_FILE.write_text(json.dumps(guests, ensure_ascii=False, indent=2), encoding="utf-8")


def is_guest(user_id: int) -> bool:
    return str(user_id) in load()


def add(user_id: int, name: str) -> None:
    guests = load()
    guests.setdefault(str(user_id), {"name": name, "added": datetime.now().isoformat(timespec="minutes"),
                                     "count": {}})
    _save(guests)


def remove(user_id: int) -> bool:
    guests = load()
    gone = guests.pop(str(user_id), None) is not None
    _save(guests)
    return gone


def used_today(user_id: int) -> int:
    return load().get(str(user_id), {}).get("count", {}).get(date.today().isoformat(), 0)


def count_one(user_id: int) -> None:
    guests = load()
    g = guests.get(str(user_id))
    if g is None:
        return
    today = date.today().isoformat()
    g["count"] = {today: g.get("count", {}).get(today, 0) + 1}   # keep only today's count
    _save(guests)


def result_path(user_id: int | str, rid: str) -> Path:
    return GUEST_DIR / str(user_id) / f"{rid}.json"


def load_result(user_id: int | str, rid: str) -> dict | None:
    path = result_path(user_id, rid)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


HELP = ("\U0001f44b You're a guest on Reel Agent.\n\n"
        "Share any Instagram reel here (Share \u2192 Telegram \u2192 this bot, or paste the link). "
        "A minute later you get notes good enough that you won't need to rewatch it: the idea, every tool and "
        "link it mentions, the steps and any code. Tap \U0001f4d6 Full notes for everything.\n\n"
        f"You can send up to {DAILY} reels a day. Planning, reminders and study plans are only for the owner.")
