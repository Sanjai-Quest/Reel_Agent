"""
Time slots: turns your saved reels into a plan that fits your free time.

- Your free time is a list of weekly windows, set with /slots in Telegram
  (e.g. "weekdays 8:30pm-9:30pm, sat-sun 5pm-7pm"), stored in data/schedule.json.
- Every reel that isn't done/skipped/entertainment becomes a task with a length (effort_minutes).
- Tasks are packed into the next 14 days of windows: deadlines first, then urgency, then oldest saved.
  A task with a deadline only goes into a window on or before that date.
- Done / Later / Skip from Telegram are stored in data/tasks.json.

The plan is recomputed from these files whenever it's needed, so it can never go stale.
"""
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

DATA = Path("data")
RESULTS = DATA / "results"
SCHEDULE = DATA / "schedule.json"
TASKS = DATA / "tasks.json"
REMINDED = DATA / "reminded.json"

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_GROUPS = {"weekdays": [0, 1, 2, 3, 4], "weekday": [0, 1, 2, 3, 4], "weekends": [5, 6], "weekend": [5, 6],
              "daily": list(range(7)), "everyday": list(range(7)), "every day": list(range(7)), "all": list(range(7))}
DEFAULT_SLOTS = [{"days": [0, 1, 2, 3, 4], "start": "20:30", "end": "21:30"},
                 {"days": [5, 6], "start": "17:00", "end": "19:00"}]
NOT_PLANNED_KINDS = {"entertainment"}
HORIZON_DAYS = 14
URGENCY_RANK = {"high": 0, "medium": 1, "low": 2}


# ---------- reading and writing your free time ----------

def _parse_time(text: str, pm_hint: bool = False) -> str:
    m = re.fullmatch(r"\s*(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?\s*", text.lower())
    if not m:
        raise ValueError(f"can't read the time '{text.strip()}'")
    hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ampm == "pm" or (ampm is None and pm_hint and hour < 12):
        hour = hour % 12 + 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"'{text.strip()}' isn't a valid time")
    return f"{hour:02d}:{minute:02d}"


def _parse_days(text: str) -> list[int]:
    text = text.strip().lower()
    if text in DAY_GROUPS:
        return DAY_GROUPS[text]
    days: list[int] = []
    for word in re.split(r"[ ,/&]+|\band\b", text):
        word = (word or "").strip()
        part = word[:3] if "-" not in word else word
        if not part:
            continue
        if "-" in part:
            a, b = (p.strip()[:3] for p in part.split("-", 1))
            if a not in DAYS or b not in DAYS:
                raise ValueError(f"can't read the days '{part}'")
            i, j = DAYS.index(a), DAYS.index(b)
            days += list(range(i, j + 1)) if i <= j else list(range(i, 7)) + list(range(0, j + 1))
        elif part in DAYS:
            days.append(DAYS.index(part))
        else:
            raise ValueError(f"can't read the day '{word}'")
    if not days:
        raise ValueError("no days given")
    return sorted(set(days))


def parse_slots(text: str) -> list[dict]:
    """'weekdays 8:30pm-9:30pm, sat-sun 5pm-7pm' -> list of {days, start, end}."""
    slots = []
    for chunk in re.split(r"[;,\n]+(?=\s*(?:mon|tue|wed|thu|fri|sat|sun|week|daily|every|all))", text.strip(), flags=re.I):
        chunk = chunk.strip(" ,;")
        if not chunk:
            continue
        m = re.match(r"(.+?)\s+(\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm)?)\s*(?:-|to|–)\s*(\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm)?)\s*$",
                     chunk, flags=re.I)
        if not m:
            raise ValueError(f"can't read '{chunk}'. Write it like: weekdays 8:30pm-9:30pm")
        end_is_pm = "pm" in m.group(3).lower()
        start = _parse_time(m.group(2), pm_hint=end_is_pm and "am" not in m.group(2).lower())
        end = _parse_time(m.group(3))
        if end <= start:
            raise ValueError(f"in '{chunk}' the end time must be after the start time")
        slots.append({"days": _parse_days(m.group(1)), "start": start, "end": end})
    if not slots:
        raise ValueError("no time slots given")
    return slots


def load_slots() -> tuple[list[dict], bool]:
    """Returns (slots, is_default)."""
    try:
        return json.loads(SCHEDULE.read_text(encoding="utf-8")), False
    except (OSError, json.JSONDecodeError):
        return DEFAULT_SLOTS, True


def save_slots(slots: list[dict]) -> None:
    SCHEDULE.write_text(json.dumps(slots, indent=2), encoding="utf-8")


def _fmt_time(hhmm: str | datetime) -> str:
    t = hhmm if isinstance(hhmm, datetime) else datetime.strptime(hhmm, "%H:%M")
    return t.strftime("%I:%M %p").lstrip("0").replace(":00 ", " ").lower()


def _fmt_days(days: list[int]) -> str:
    for name, group in (("every day", list(range(7))), ("weekdays", [0, 1, 2, 3, 4]), ("weekends", [5, 6])):
        if days == group:
            return name
    return ", ".join(DAYS[d].capitalize() for d in days)


def describe_slots(slots: list[dict]) -> str:
    return "\n".join(f"\u2022 {_fmt_days(s['days'])}: {_fmt_time(s['start'])} - {_fmt_time(s['end'])}" for s in slots)


# ---------- task state (done / later / skip) ----------

def load_tasks() -> dict:
    try:
        return json.loads(TASKS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def set_task(rid: str, status: str, not_before: datetime | None = None) -> None:
    tasks = load_tasks()
    tasks[rid] = {"status": status, "not_before": not_before.isoformat(timespec="minutes") if not_before else None,
                  "at": datetime.now().isoformat(timespec="minutes")}
    TASKS.write_text(json.dumps(tasks, indent=2), encoding="utf-8")


# ---------- the plan ----------

def windows(slots: list[dict], now: datetime, days: int = HORIZON_DAYS) -> list[list[datetime]]:
    """Concrete [start, end] windows from now on, earliest first; a window already running starts now."""
    out = []
    for offset in range(days + 1):
        day = now.date() + timedelta(days=offset)
        for s in slots:
            if day.weekday() not in s["days"]:
                continue
            start = datetime.combine(day, datetime.strptime(s["start"], "%H:%M").time())
            end = datetime.combine(day, datetime.strptime(s["end"], "%H:%M").time())
            if end <= now:
                continue
            out.append([max(start, now.replace(second=0, microsecond=0)), end])
    return sorted(out)


def window_now(slots: list[dict], now: datetime) -> list[datetime] | None:
    for w in windows(slots, now, days=0):
        if w[0] <= now < w[1]:
            return w
    return None


def all_results() -> list[dict]:
    items = []
    for path in RESULTS.glob("*.json"):
        try:
            items.append(json.loads(path.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            continue
    return items


def _deadline(r: dict) -> date | None:
    try:
        return datetime.strptime(r.get("deadline") or "", "%Y-%m-%d").date()
    except ValueError:
        return None


def open_tasks() -> list[dict]:
    tasks = load_tasks()
    out = []
    for r in all_results():
        state = tasks.get(r["id"], {})
        if state.get("status") in ("done", "skipped") or r.get("kind") in NOT_PLANNED_KINDS:
            continue
        if r.get("urgency") == "expired":
            continue
        if r.get("radar") in ("new", "dismissed"):
            continue  # radar events are planned only after you tap "Plan it"
        r = dict(r)
        r["_not_before"] = datetime.fromisoformat(state["not_before"]) if state.get("not_before") else None
        out.append(r)
    # deadlines first (soonest first), then urgency, then the oldest save
    return sorted(out, key=lambda r: (_deadline(r) or date.max, URGENCY_RANK.get(r.get("urgency"), 3),
                                      r.get("processed_at", "")))


def plan(now: datetime | None = None) -> dict:
    """{'assignments': [{id, title, start, end, minutes, url, deadline}], 'unplanned': [{id, title, reason}]}"""
    now = now or datetime.now()
    slots, _ = load_slots()
    wins = [{"start": s, "end": e, "cursor": s} for s, e in windows(slots, now)]
    assignments, unplanned = [], []
    for r in open_tasks():
        minutes = max(5, min(90, int(r.get("effort_minutes") or 15)))
        deadline = _deadline(r)
        placed = False
        for w in wins:
            if r["_not_before"] and w["start"] < r["_not_before"]:
                continue
            if deadline and w["start"].date() > deadline:
                break
            free = (w["end"] - w["cursor"]).total_seconds() / 60
            length = (w["end"] - w["start"]).total_seconds() / 60
            fits = free >= minutes or (w["cursor"] == w["start"] and minutes > length)  # long task: whole window
            if not fits:
                continue
            start = w["cursor"]
            end = min(w["end"], start + timedelta(minutes=minutes))
            w["cursor"] = end
            assignments.append({"id": r["id"], "title": r.get("topic") or r["id"], "start": start, "end": end,
                                "minutes": int((end - start).total_seconds() // 60), "url": r.get("url", ""),
                                "deadline": r.get("deadline"), "urgency": r.get("urgency")})
            placed = True
            break
        if not placed:
            reason = (f"no free slot before its deadline ({deadline:%a %d %b})" if deadline
                      else f"no free slot in the next {HORIZON_DAYS} days")
            unplanned.append({"id": r["id"], "title": r.get("topic") or r["id"], "reason": reason,
                              "deadline": r.get("deadline")})
    return {"assignments": sorted(assignments, key=lambda a: a["start"]), "unplanned": unplanned}


def slot_of(rid: str, now: datetime | None = None) -> dict | None:
    return next((a for a in plan(now)["assignments"] if a["id"] == rid), None)


def when(dt: datetime, now: datetime | None = None) -> str:
    now = now or datetime.now()
    if dt.date() == now.date():
        day = "Today"
    elif dt.date() == now.date() + timedelta(days=1):
        day = "Tomorrow"
    else:
        day = dt.strftime("%a %d %b")
    return f"{day} {_fmt_time(dt)}"


# ---------- reminders bookkeeping ----------

def load_reminded() -> set[str]:
    try:
        return set(json.loads(REMINDED.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return set()


def mark_reminded(key: str) -> None:
    keys = sorted(load_reminded() | {key})[-500:]
    REMINDED.write_text(json.dumps(keys), encoding="utf-8")
