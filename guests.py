"""
Guests: people who can use the bot for "reel in, notes out".

A guest's reels are processed like the owner's, but the result goes to the guest's own chat and is saved under
data/guests/<user id>/, never in the owner's library, plan, reminders or study plans. Guest notes are written for
a general viewer, not from the owner's /me profile.

Two kinds of guest:
- Let in by the owner (the "Let them use it" button): GUEST_DAILY reels a day (default 10).
- Open mode (GUEST_MODE=open, or /guests open): anyone who opens the bot becomes a guest on their own, with
  much tighter limits, because the spare Instagram account, Groq's free tier and the 1 GiB VM are shared:
    OPEN_DAILY reels a day each (default 3), and OPEN_TOTAL ever if set (default 0, no lifetime limit),
    OPEN_TRIES download attempts a day each, failed ones included (default 4),
    OPEN_DAY_CAP downloads a day across all open guests (default 8), then "busy today",
    reels up to OPEN_MAX_S seconds and OPEN_MAX_MB megabytes (defaults 90 and 40), checked before download.
  Anyone who floods the bot is ignored, then muted for a day. The owner can block anyone with /guests.

The mode, the block list and today's shared counters live in data/guest_settings.json.
"""
import json
import os
import time
from collections import defaultdict, deque
from datetime import date, datetime, timedelta
from pathlib import Path

DATA = Path("data")
GUESTS_FILE = DATA / "guests.json"
SETTINGS_FILE = DATA / "guest_settings.json"
GUEST_DIR = DATA / "guests"
GUEST_LABELS = DATA / "guest_labels.jsonl"   # guests' Right / Wrong kind taps, kept apart from the owner's labels.jsonl


def _int(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, str(default))))
    except ValueError:
        return default


DAILY = _int("GUEST_DAILY", 10)          # guests the owner let in
OPEN_DAILY = _int("OPEN_DAILY", 3)        # open-mode guests: reels a day each
OPEN_TOTAL = _int("OPEN_TOTAL", 0)        # ... and in total, ever (0 = no lifetime limit)
OPEN_TRIES = _int("OPEN_TRIES", 4)        # ... download attempts a day each, failed ones included
OPEN_DAY_CAP = _int("OPEN_DAY_CAP", 8)    # downloads a day across all open-mode guests
OPEN_MAX_S = _int("OPEN_MAX_S", 90)       # longest reel an open-mode guest can send, in seconds
OPEN_MAX_MB = _int("OPEN_MAX_MB", 40)     # biggest file, in MB
MODES = ("open", "approval")

GUEST_ME = ("The viewer is a general audience member, not a specific person. In for_you, give advice any "
            "student or early-career person could use; don't assume their projects, name or goals.")


# ---------- files ----------

def load() -> dict:
    try:
        return json.loads(GUESTS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save(guests: dict) -> None:
    DATA.mkdir(exist_ok=True)
    GUESTS_FILE.write_text(json.dumps(guests, ensure_ascii=False, indent=2), encoding="utf-8")


def settings() -> dict:
    try:
        s = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        s = {}
    s.setdefault("blocked", {})
    s.setdefault("day", {})
    return s


def _save_settings(s: dict) -> None:
    DATA.mkdir(exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------- mode and blocking ----------

def mode() -> str:
    """'open' (anyone becomes a guest, tight limits) or 'approval' (the owner lets each person in)."""
    m = settings().get("mode") or os.getenv("GUEST_MODE", "open")
    return m if m in MODES else "approval"


def set_mode(m: str) -> None:
    s = settings()
    s["mode"] = m
    _save_settings(s)


def is_blocked(user_id: int) -> bool:
    return str(user_id) in settings()["blocked"]


def block(user_id: int, name: str) -> None:
    s = settings()
    s["blocked"][str(user_id)] = name
    _save_settings(s)
    remove(user_id)


def unblock(user_id: int) -> bool:
    s = settings()
    gone = s["blocked"].pop(str(user_id), None) is not None
    _save_settings(s)
    return gone


# ---------- guests ----------

def is_guest(user_id: int) -> bool:
    return str(user_id) in load()


def is_open_guest(user_id: int) -> bool:
    return load().get(str(user_id), {}).get("via") == "open"


def add(user_id: int, name: str, via: str = "owner") -> None:
    """via='owner': let in by the owner (normal limits). via='open': joined by themselves in open mode."""
    guests = load()
    g = guests.setdefault(str(user_id), {"name": name, "added": datetime.now().isoformat(timespec="minutes"),
                                         "count": {}})
    if via == "owner" or "via" not in g:
        g["via"] = via   # the owner letting someone in lifts them out of the open-mode limits
    _save(guests)


def remove(user_id: int) -> bool:
    guests = load()
    gone = guests.pop(str(user_id), None) is not None
    _save(guests)
    return gone


def used_today(user_id: int) -> int:
    return load().get(str(user_id), {}).get("count", {}).get(date.today().isoformat(), 0)


def tries_today(user_id: int) -> int:
    return load().get(str(user_id), {}).get("tries", {}).get(date.today().isoformat(), 0)


def total(user_id: int) -> int:
    return load().get(str(user_id), {}).get("total", 0)


def _day() -> dict:
    """Today's shared counters (reset when the date changes)."""
    s = settings()
    today = date.today().isoformat()
    if s["day"].get("date") != today:
        s["day"] = {"date": today, "open_tries": 0, "busy_told": [], "alerts": 0}
    return s


def open_tries_today() -> int:
    return _day()["day"]["open_tries"]


def open_refusal(user_id: int) -> str | None:
    """Why an open-mode guest can't send a reel right now, or None if they can. Checked before any download."""
    if OPEN_TOTAL and total(user_id) >= OPEN_TOTAL:
        return "total"
    if used_today(user_id) >= OPEN_DAILY:
        return "daily"
    if tries_today(user_id) >= OPEN_TRIES:
        return "tries"
    if open_tries_today() >= OPEN_DAY_CAP:
        return "busy"
    return None


def note_try(user_id: int) -> None:
    """Count a download attempt (it costs a request on the spare Instagram account, even if it fails)."""
    guests = load()
    g = guests.get(str(user_id))
    if g is None:
        return
    today = date.today().isoformat()
    g["tries"] = {today: g.get("tries", {}).get(today, 0) + 1}
    _save(guests)
    if g.get("via") == "open":
        s = _day()
        s["day"]["open_tries"] += 1
        _save_settings(s)


def count_one(user_id: int) -> None:
    guests = load()
    g = guests.get(str(user_id))
    if g is None:
        return
    today = date.today().isoformat()
    g["count"] = {today: g.get("count", {}).get(today, 0) + 1}   # keep only today's count
    g["total"] = g.get("total", 0) + 1
    _save(guests)


def tell_busy_once(user_id: int) -> bool:
    """True the first time today this person hits the shared cap, so they hear "busy" once, not on every try."""
    s = _day()
    told = s["day"]["busy_told"]
    if str(user_id) in told:
        return False
    told.append(str(user_id))
    _save_settings(s)
    return True


def alert_allowed(limit: int = 10) -> bool:
    """At most `limit` "someone started using your bot" messages to the owner a day."""
    s = _day()
    if s["day"]["alerts"] >= limit:
        return False
    s["day"]["alerts"] += 1
    _save_settings(s)
    return True


def muted(user_id: int) -> bool:
    until = load().get(str(user_id), {}).get("muted_until")
    return bool(until) and until > datetime.now().isoformat(timespec="minutes")


def mute(user_id: int, hours: int = 24) -> None:
    guests = load()
    g = guests.get(str(user_id))
    if g is None:
        return
    g["muted_until"] = (datetime.now() + timedelta(hours=hours)).isoformat(timespec="minutes")
    _save(guests)


# ---------- flood control (in memory: a restart forgets, which only makes it kinder) ----------

_recent: dict[int, deque] = defaultdict(deque)


def flood(user_id: int, now: float | None = None) -> str | None:
    """'mute' after 20 messages in 10 minutes, 'drop' after 5 in a minute, else None."""
    now = time.time() if now is None else now
    q = _recent[user_id]
    q.append(now)
    while q and now - q[0] > 600:
        q.popleft()
    if len(q) > 20:
        return "mute"
    if sum(1 for t in q if now - t <= 60) > 5:
        return "drop"
    return None


# ---------- results ----------

def result_path(user_id: int | str, rid: str) -> Path:
    return GUEST_DIR / str(user_id) / f"{rid}.json"


def load_result(user_id: int | str, rid: str) -> dict | None:
    path = result_path(user_id, rid)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def save_result(user_id: int | str, record: dict) -> None:
    path = result_path(user_id, record["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")


def card_rows(record: dict, has_calendar: bool, rated: bool = False) -> list[list[tuple[str, str]]]:
    """Buttons under a guest's result card, as (text, callback data) pairs. "url:" data means a link button."""
    rid = record["id"]
    top = [("\U0001f4d6 Full notes", f"gn:{rid}")]
    if has_calendar:
        top.append(("\U0001f4c5 Add to calendar", f"gcal:{rid}"))
    rows = [top]
    if not rated:
        rows.append([("\U0001f44d Right kind", f"gok:{rid}"), ("\U0001f44e Wrong kind", f"gbad:{rid}")])
    if record.get("comment_ask") and str(record.get("url", "")).startswith("http"):
        rows.append([("\U0001f4ac Open reel to comment", "url:" + record["url"])])
    return rows


# ---------- ratings ----------

def save_label(user_id: int, rid: str, predicted: str, label: str) -> None:
    entry = {"guest": user_id, "id": rid, "predicted": predicted, "label": label, "correct": predicted == label,
             "at": datetime.now().isoformat(timespec="seconds")}
    with GUEST_LABELS.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def latest_labels() -> dict:
    """One rating per guest and reel; a later correction replaces an earlier one."""
    labels = {}
    if GUEST_LABELS.exists():
        for line in GUEST_LABELS.read_text(encoding="utf-8").split("\n"):  # not splitlines(), see CLAUDE.md
            try:
                entry = json.loads(line)
                labels[(entry["guest"], entry["id"])] = entry
            except (json.JSONDecodeError, KeyError):
                continue
    return labels


def accuracy_line() -> str:
    labels = latest_labels()
    if not labels:
        return "Guests: no ratings yet."
    right = sum(1 for e in labels.values() if e["correct"])
    people = len({g for g, _ in labels})
    return (f"Guests: {right}/{len(labels)} = {100 * right / len(labels):.0f}% right "
            f"({people} {'person' if people == 1 else 'people'})")


# ---------- text ----------

HELP = ("\U0001f44b You're a guest on Reel Agent.\n\n"
        "Share any Instagram reel here (Share \u2192 Telegram \u2192 this bot, or paste the link). "
        "A minute later you get notes good enough that you won't need to rewatch it: the idea, every tool and "
        "link it mentions, the steps and any code. Tap \U0001f4d6 Full notes for everything.\n\n"
        "If a reel has a deadline or event date, \U0001f4c5 Add to calendar puts it in your phone's calendar.\n\n"
        f"You can send up to {DAILY} reels a day. Planning, reminders and study plans are only for the owner.")


def limit_text() -> str:
    """The open-mode limit in words, e.g. "3 reels a day" or "1 reel a day, 3 in total"."""
    text = f"{OPEN_DAILY} reel{'' if OPEN_DAILY == 1 else 's'} a day"
    return text + (f", {OPEN_TOTAL} in total" if OPEN_TOTAL else "")


def open_help() -> str:
    return ("\U0001f44b Hi! This is Reel Agent, a personal AI agent. You can try it here.\n\n"
            "Share an Instagram reel (Share \u2192 Telegram \u2192 this bot, or paste the link). "
            "A minute or two later you get notes good enough that you won't need to rewatch it: the idea, the "
            "tools and links it mentions, the steps and any code. Tap \U0001f4d6 Full notes for everything. "
            "If it has a deadline or event date, \U0001f4c5 Add to calendar puts it in your phone's calendar.\n\n"
            "It runs on one small server with free API limits, so trying it is kept small:\n"
            f"\u2022 {limit_text()}\n"
            f"\u2022 reels up to {OPEN_MAX_S} seconds\n"
            "\u2022 the owner's own reels go first, so yours may wait a little\n\n"
            "Planning, reminders, events and study plans are only for the owner.")


def refusal_text(reason: str, repo_url: str) -> str:
    own = f"\n\nWant your own, with no limits? The code and setup steps are here: {repo_url}"
    if reason == "total":
        return f"That's your {OPEN_TOTAL} reels to try it. Thanks for trying Reel Agent!" + own
    if reason == "daily":
        return (f"That's today's {OPEN_DAILY} reels. You can send more tomorrow." if OPEN_DAILY != 1
                else "That's today's reel. You can send another one tomorrow.")
    if reason == "tries":
        return "That's enough tries for today. Send another reel tomorrow."
    if reason == "busy":
        return "\U0001f6a7 Reel Agent is busy today. Try again tomorrow." + own
    return "Can't take that one right now."
