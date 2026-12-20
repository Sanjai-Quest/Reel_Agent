"""
Events radar: finds open hackathons that fit you, without you sharing a reel.

Sources (their public listing endpoints; not official APIs, so any of them can change or break):
  Devpost, Unstop, Devfolio
Filter (data/events.json, change with /events in Telegram):
  online events, or in-person in your cities; registration still open; matches your topics
Each new match is saved as a normal result (kind hackathon_or_event) so it gets a card, a planned slot
before its deadline, reminders, search, and the calendar button, like any reel.
"""
import hashlib
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

DATA = Path("data")
RESULTS = DATA / "results"
SETTINGS = DATA / "events.json"
STATUS = DATA / "events_status.json"
DEFAULTS = {
    "online": True,
    "cities": ["chennai"],
    "topics": ["ai", "ml", "machine learning", "genai", "generative", "llm", "data", "web", "open innovation",
               "agent", "cloud", "fintech", "healthtech", "student"],
    "max_new_per_run": 5,
}
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36",
      "Accept": "application/json, text/plain, */*"}
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


# ---------- settings ----------

def load_settings() -> dict:
    try:
        return {**DEFAULTS, **json.loads(SETTINGS.read_text(encoding="utf-8"))}
    except (OSError, json.JSONDecodeError):
        return dict(DEFAULTS)


def save_settings(settings: dict) -> None:
    SETTINGS.write_text(json.dumps(settings, indent=2), encoding="utf-8")


def describe_settings(s: dict) -> str:
    where = (["online"] if s["online"] else []) + [c.title() for c in s["cities"]]
    return f"Where: {', '.join(where) or 'anywhere'}\nTopics: {', '.join(s['topics']) or 'any'}"


# ---------- small helpers ----------

def _get(d, *paths, default=None):
    """First non-empty value among dotted paths, e.g. _get(x, 'a.b', 'c')."""
    for path in paths:
        cur = d
        for key in path.split("."):
            cur = cur.get(key) if isinstance(cur, dict) else None
            if cur is None:
                break
        if cur not in (None, "", [], {}):
            return cur
    return default


def _date(value) -> date | None:
    if not value:
        return None
    if isinstance(value, (int, float)):  # epoch seconds or ms
        return datetime.fromtimestamp(value / 1000 if value > 1e11 else value).date()
    text = str(value).strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def devpost_end(period: str) -> date | None:
    """'Nov 20 - Dec 15, 2026' / 'Dec 01 - 31, 2026' / 'Dec 05, 2026 - Jan 20, 2027' -> end date."""
    if not period or " - " not in period:
        return _date(period)
    left, right = (p.strip() for p in period.split(" - ", 1))
    m = re.fullmatch(r"(\d{1,2}),\s*(\d{4})", right)
    if m:  # same month as the start
        month = MONTHS.get(left[:3].lower())
        return date(int(m.group(2)), month, int(m.group(1))) if month else None
    return _date(right) or _date(re.sub(r"\s+", " ", right))


def _uid(source: str, url: str) -> str:
    return "ev_" + hashlib.sha1(f"{source}:{url}".encode()).hexdigest()[:10]


def _event(source, title, url, deadline, online, city="", themes=(), organizer="", prize="", starts=None) -> dict:
    return {"id": _uid(source, url), "source": source, "title": (title or "").strip(), "url": url, "deadline": deadline,
            "online": bool(online), "city": (city or "").strip(), "themes": [t for t in themes if t],
            "organizer": (organizer or "").strip(), "prize": re.sub(r"<[^>]+>", "", str(prize or "")).strip(),
            "starts": starts}


# ---------- sources ----------

def fetch_devpost() -> list[dict]:
    r = requests.get("https://devpost.com/api/hackathons", headers=UA, timeout=25,
                     params={"status[]": ["open", "upcoming"], "order_by": "deadline", "per_page": 60})
    r.raise_for_status()
    out = []
    for h in r.json().get("hackathons", []):
        if h.get("invite_only"):
            continue
        location = _get(h, "displayed_location.location", default="") or ""
        online = "online" in location.lower()
        out.append(_event("Devpost", h.get("title"), h.get("url"), devpost_end(h.get("submission_period_dates", "")),
                          online, "" if online else location, [t.get("name") for t in h.get("themes", [])],
                          h.get("organization_name"), h.get("prize_amount")))
    return out


def fetch_unstop() -> list[dict]:
    r = requests.get("https://unstop.com/api/public/opportunity/search-result", headers=UA, timeout=25,
                     params={"opportunity": "hackathons", "per_page": 40, "oppstatus": "open"})
    r.raise_for_status()
    items = _get(r.json(), "data.data", default=[]) or []
    out = []
    for h in items if isinstance(items, list) else []:
        if not h.get("regn_open", 1):
            continue
        url = h.get("seo_url") or f"https://unstop.com/{str(h.get('public_url', '')).lstrip('/')}"
        city = _get(h, "address_with_country_logo.city", default="") or ""
        themes = [w.get("name") for w in h.get("workfunction") or [] if isinstance(w, dict)]
        themes += [k.get("skill_name") or k.get("skill") for k in h.get("required_skills") or [] if isinstance(k, dict)]
        prize = next((p.get("cash") or p.get("others") for p in h.get("prizes") or []
                      if isinstance(p, dict) and (p.get("cash") or p.get("others"))), "")
        ev = _event("Unstop", h.get("title"), url,
                    _date(_get(h, "regnRequirements.end_regn_dt", "end_date")),
                    str(h.get("region", "")).lower() in ("online", "hybrid"), city, themes,
                    _get(h, "organisation.name"), prize)
        ev["_blob"] = re.sub(r"<[^>]+>", " ", str(h.get("details") or ""))[:3000]
        out.append(ev)
    return out


def fetch_devfolio() -> list[dict]:
    r = requests.post("https://api.devfolio.co/api/search/hackathons", headers=UA, timeout=25,
                      json={"type": "application_open", "from": 0, "size": 40})
    r.raise_for_status()
    hits = _get(r.json(), "hits.hits", default=[]) or []
    out = []
    for hit in hits:
        h = hit.get("_source", hit)
        slug = h.get("slug", "")
        out.append(_event("Devfolio", h.get("name"), f"https://{slug}.devfolio.co/" if slug else h.get("url", ""),
                          _date(_get(h, "hackathon_setting.reg_ends_at", "reg_ends_at", "ends_at")),
                          bool(h.get("is_online")), _get(h, "city", "location", default=""),
                          [t.get("name") if isinstance(t, dict) else t for t in h.get("themes", []) or []],
                          _get(h, "organization.name", "organizer_name"), _get(h, "prize", "prizes_total"),
                          _date(h.get("starts_at"))))
    return out


SOURCES = {"Devpost": fetch_devpost, "Unstop": fetch_unstop, "Devfolio": fetch_devfolio}


# ---------- filter and save ----------

def matches(ev: dict, s: dict, today: date) -> bool:
    if not ev["title"] or not ev["url"] or not ev["deadline"] or ev["deadline"] < today:
        return False
    where_ok = (s["online"] and ev["online"]) or any(c.lower() in ev["city"].lower() for c in s["cities"])
    if not where_ok:
        return False
    if not s["topics"]:
        return True
    text = f"{ev['title']} {' '.join(ev['themes'])} {ev.get('_blob', '')}".lower()
    return any(re.search(rf"\b{re.escape(t.lower())}\b", text) for t in s["topics"])


def to_record(ev: dict) -> dict:
    where = "Online" if ev["online"] else ev["city"] or "In person"
    bits = [where, ev["source"]] + ([ev["organizer"]] if ev["organizer"] else []) + \
           ([f"prize {ev['prize']}"] if ev["prize"] else [])
    return {
        "id": ev["id"], "url": ev["url"], "source": "events_radar", "event_source": ev["source"],
        "topic": ev["title"][:80], "kind": "hackathon_or_event",
        "summary": f"{ev['title']}: open hackathon on {ev['source']}, registration closes {ev['deadline']:%d %b %Y}.",
        "tldr": " \u00b7 ".join(bits), "lesson": [], "key_points": [f"Where: {where}"] +
        ([f"Themes: {', '.join(ev['themes'][:6])}"] if ev["themes"] else []) +
        ([f"Prize: {ev['prize']}"] if ev["prize"] else []) + [f"Registration closes: {ev['deadline']:%a %d %b %Y}"],
        "items": [], "steps": ["Open the event page and read the rules and eligibility",
                               "Decide on a team (or solo) and an idea", "Register before the deadline"],
        "code": None, "why_it_works": "", "for_you": "", "done_for_you": {"title": "", "content": ""},
        "flashcards": [], "action": f"Check the rules and register on {ev['source']}", "effort_minutes": 20,
        "deadline": ev["deadline"].isoformat(), "deadline_source": f"listed on {ev['source']}",
        "links_mentioned": [ev["url"]], "tags": ["hackathon", "event"] + [t.lower() for t in ev["themes"][:3]],
        "caption": "", "transcript": "", "screen_text": "", "uploader": ev["source"],
        "model": "events_radar", "engine": "events_radar",
        "processed_at": datetime.now().isoformat(timespec="seconds"),
    }


def run(today: date | None = None) -> tuple[list[dict], dict]:
    """Fetch all sources, return (new records saved, status per source). Never raises."""
    today = today or date.today()
    s = load_settings()
    status, found = {}, []
    for name, fetch in SOURCES.items():
        try:
            events = fetch()
            kept = [e for e in events if matches(e, s, today)]
            status[name] = f"ok: {len(events)} open, {len(kept)} match you"
            found += kept
        except Exception as exc:
            status[name] = f"failed: {str(exc)[:120]}"
    new = []
    for ev in sorted(found, key=lambda e: e["deadline"]):
        path = RESULTS / f"{ev['id']}.json"
        if path.exists() or len(new) >= s["max_new_per_run"]:
            continue
        record = to_record(ev)
        days = (ev["deadline"] - today).days
        record["urgency"] = "high" if days <= 3 else "medium" if days <= 14 else "low"
        record["radar"] = "new"        # not planned until you tap "Plan it"
        record["notified"] = True      # sent as one radar message, not one card each
        RESULTS.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        new.append(record)
    STATUS.write_text(json.dumps({"at": datetime.now().isoformat(timespec="minutes"), "sources": status}, indent=2),
                      encoding="utf-8")
    return new, status


def set_radar(rid: str, state: str) -> dict | None:
    """state: 'interested' (gets planned) or 'dismissed'."""
    path = RESULTS / f"{rid}.json"
    if not path.exists():
        return None
    record = json.loads(path.read_text(encoding="utf-8"))
    record["radar"] = state
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def where_of(r: dict) -> str:
    return r.get("key_points", ["Where: ?"])[0].removeprefix("Where: ")


def digest(records: list[dict], title: str) -> tuple[str, list[list[dict]]]:
    """Text plus button rows ({'text', 'callback_data'} dicts) for a list of radar events."""
    lines, rows = [title], []
    for i, r in enumerate(records, 1):
        due = datetime.strptime(r["deadline"], "%Y-%m-%d").date()
        days = (due - date.today()).days
        left = "today" if days == 0 else "1 day left" if days == 1 else f"{days} days left"
        star = " ⭐" if r.get("radar") == "interested" else ""
        lines.append(f"\n{i}. {r['topic']}{star}\n   {where_of(r)} · {r['event_source']} · closes "
                     f"{due:%d %b} ({left})")
        btns = [{"text": f"📖 {i}", "callback_data": f"notes:{r['id']}"}]
        if r.get("radar") != "interested":
            btns.append({"text": f"⭐ Plan {i}", "callback_data": f"evyes:{r['id']}"})
        btns.append({"text": f"✖ {i}", "callback_data": f"evno:{r['id']}"})
        rows.append(btns)
    return "\n".join(lines)[:4000], rows


def open_events() -> list[dict]:
    items = []
    for path in RESULTS.glob("ev_*.json"):
        try:
            r = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if (r.get("deadline") or "") >= date.today().isoformat() and r.get("radar") != "dismissed":
            items.append(r)
    return sorted(items, key=lambda r: r["deadline"])


def last_status() -> dict:
    try:
        return json.loads(STATUS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
