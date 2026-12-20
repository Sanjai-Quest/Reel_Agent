"""
Events radar: finds open hackathons that fit you, without you sharing a reel.

Sources (their public listing endpoints; not official APIs, so any of them can change or break):
  Devpost, Unstop, Devfolio (hackathons) and Luma (meetups, talks, workshops near your city)
Daily: hackathons and Luma events that match your topics. Friday evening: everything on Luma near you
this Saturday and Sunday, topic matches first.
Filter (data/events.json, change with /events in Telegram):
  online events, or in-person in your cities; registration still open; matches your topics
Each new match is saved as a normal result (kind hackathon_or_event) so it gets a card, a planned slot
before its deadline, reminders, search, and the calendar button, like any reel.
"""
import hashlib
import json
import math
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
    "max_new_per_run": 6,
    "lat": 13.0827, "lng": 80.2707,   # Chennai; Luma is searched around this point
    "radius_km": 60,
}
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36",
      "Accept": "application/json, text/plain, */*"}
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


# ---------- settings ----------

CITY_POINTS = {"chennai": (13.0827, 80.2707), "bangalore": (12.9716, 77.5946), "bengaluru": (12.9716, 77.5946),
               "hyderabad": (17.3850, 78.4867), "coimbatore": (11.0168, 76.9558), "mumbai": (19.0760, 72.8777),
               "pune": (18.5204, 73.8567), "delhi": (28.6139, 77.2090), "kochi": (9.9312, 76.2673),
               "madurai": (9.9252, 78.1198), "trichy": (10.7905, 78.7047)}


def load_settings() -> dict:
    try:
        return {**DEFAULTS, **json.loads(SETTINGS.read_text(encoding="utf-8"))}
    except (OSError, json.JSONDecodeError):
        return dict(DEFAULTS)


def save_settings(settings: dict) -> None:
    SETTINGS.write_text(json.dumps(settings, indent=2), encoding="utf-8")


def describe_settings(s: dict) -> str:
    where = (["online"] if s["online"] else []) + [c.title() for c in s["cities"]]
    near = next((c.title() for c, pt in CITY_POINTS.items() if pt == (s["lat"], s["lng"])), f"{s['lat']}, {s['lng']}")
    return (f"Hackathons: {', '.join(where) or 'anywhere'}\nLuma events: within {s['radius_km']} km of {near}\n"
            f"Topics: {', '.join(s['topics']) or 'any'}")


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


def _km(lat1, lng1, lat2, lng2) -> float:
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2 +
         math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lng2 - lng1) * p / 2) ** 2)
    return 12742 * math.asin(math.sqrt(a))


def _local(iso: str) -> datetime | None:
    """UTC time from Luma -> this laptop's local time, without a time zone (like your slots)."""
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
    except (ValueError, AttributeError):
        return None


def fetch_luma() -> list[dict]:
    s = load_settings()
    out, cursor = [], None
    for _ in range(3):  # up to 3 pages
        params = {"latitude": s["lat"], "longitude": s["lng"], "pagination_limit": 50}
        if cursor:
            params["pagination_cursor"] = cursor
        r = requests.get("https://api.lu.ma/discover/get-paginated-events", headers=UA, timeout=25, params=params)
        r.raise_for_status()
        body = r.json()
        for entry in body.get("entries", []):
            e = entry.get("event") or {}
            start, end = _local(e.get("start_at") or entry.get("start_at")), _local(e.get("end_at"))
            if not e.get("url") or not start:
                continue
            online = e.get("location_type") == "online"
            coord = e.get("coordinate") or {}
            if not online and coord.get("latitude") is not None and \
                    _km(s["lat"], s["lng"], coord["latitude"], coord["longitude"]) > s["radius_km"]:
                continue
            geo = e.get("geo_address_info") or {}
            area = ", ".join(x for x in (geo.get("sublocality"), geo.get("city")) if x) or geo.get("city_state", "")
            cal = entry.get("calendar") or {}
            ticket = entry.get("ticket_info") or {}
            price = "free" if ticket.get("is_free") else "paid" if ticket else ""
            if ticket.get("require_approval"):
                price += ", needs approval"
            hosts = [h.get("name") for h in entry.get("hosts") or [] if h.get("name")]
            ev = _event("Luma", e.get("name"), f"https://luma.com/{e['url']}", start.date(), online,
                        "" if online else area, [], cal.get("name") or (hosts[0] if hosts else ""), "", start)
            ev.update({"ends": end, "price": price.strip(", "),
                       "address": geo.get("full_address") if geo.get("mode") == "shown" else "",
                       "_blob": " ".join([cal.get("name") or "", cal.get("description_short") or ""] + hosts)})
            out.append(ev)
        cursor = body.get("next_cursor")
        if not body.get("has_more") or not cursor:
            break
    return out


SOURCES = {"Devpost": fetch_devpost, "Unstop": fetch_unstop, "Devfolio": fetch_devfolio, "Luma": fetch_luma}


# ---------- filter and save ----------

def matches(ev: dict, s: dict, today: date) -> bool:
    if not ev["title"] or not ev["url"] or not ev["deadline"] or ev["deadline"] < today:
        return False
    where_ok = (s["online"] and ev["online"]) or any(c.lower() in ev["city"].lower() for c in s["cities"])
    if ev["source"] == "Luma":
        where_ok = True  # already searched around your location
    if not where_ok:
        return False
    return topic_match(ev, s)


def topic_match(ev: dict, s: dict) -> bool:
    if not s["topics"]:
        return True
    text = f"{ev['title']} {' '.join(ev['themes'])} {ev.get('_blob', '')}".lower()
    return any(re.search(rf"\b{re.escape(t.lower())}\b", text) for t in s["topics"])


def to_record(ev: dict) -> dict:
    if ev["source"] == "Luma":
        return luma_record(ev)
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


def luma_record(ev: dict) -> dict:
    where = "Online" if ev["online"] else ev["city"] or "Chennai"
    start, end = ev["starts"], ev.get("ends")
    timing = f"{start:%a %d %b, %I:%M %p}".replace(" 0", " ") + (f" to {end:%I:%M %p}".replace(" 0", " ") if end else "")
    bits = [where, timing] + ([ev["price"]] if ev.get("price") else []) + ([ev["organizer"]] if ev["organizer"] else [])
    points = [f"Where: {where}", f"When: {timing}"] + ([f"Address: {ev['address']}"] if ev.get("address") else []) + \
             ([f"Entry: {ev['price']}"] if ev.get("price") else []) + ([f"Host: {ev['organizer']}"] if ev["organizer"] else [])
    return {
        "id": ev["id"], "url": ev["url"], "source": "events_radar", "event_source": "Luma",
        "topic": ev["title"][:80], "kind": "hackathon_or_event",
        "summary": f"{ev['title']}: event on Luma, {timing}.", "tldr": " \u00b7 ".join(bits),
        "lesson": [], "key_points": points, "items": [],
        "steps": ["Open the Luma page and check the agenda", "RSVP (register) on Luma",
                  "Add it to your calendar with the \U0001f4c5 button"],
        "code": None, "why_it_works": "", "for_you": "", "done_for_you": {"title": "", "content": ""},
        "flashcards": [], "action": "RSVP on Luma", "effort_minutes": 10,
        "deadline": start.date().isoformat(), "deadline_source": "event day on Luma",
        "starts": start.isoformat(timespec="minutes"), "ends": end.isoformat(timespec="minutes") if end else None,
        "links_mentioned": [ev["url"]], "tags": ["event", "meetup", "luma"],
        "caption": "", "transcript": "", "screen_text": "", "uploader": ev["organizer"] or "Luma",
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
            for e in events:
                e["_match"] = e in kept
            # Luma: keep everything near you (for the weekend list); others: only matches
            found += [e for e in events if e in kept or
                      (name == "Luma" and e["title"] and e["deadline"] and e["deadline"] >= today)]
        except Exception as exc:
            status[name] = f"failed: {str(exc)[:120]}"
    new = []
    for ev in sorted(found, key=lambda e: e["deadline"]):
        path = RESULTS / f"{ev['id']}.json"
        if path.exists():
            continue
        record = to_record(ev)
        record["topic_match"] = ev["_match"]
        days = (ev["deadline"] - today).days
        record["urgency"] = "high" if days <= 3 else "medium" if days <= 14 else "low"
        record["radar"] = "new"        # not planned until you tap "Plan it"
        record["notified"] = True      # sent as one radar message, not one card each
        RESULTS.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        if ev["_match"] and len(new) < s["max_new_per_run"]:
            new.append(record)  # announced now; the rest still show in /events and /weekend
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


def digest(records: list[dict], title: str, mark_match: bool = False) -> tuple[str, list[list[dict]]]:
    """Text plus button rows ({'text', 'callback_data'} dicts) for a list of radar events."""
    lines, rows = [title], []
    for i, r in enumerate(records, 1):
        due = datetime.strptime(r["deadline"], "%Y-%m-%d").date()
        days = (due - date.today()).days
        left = "today" if days == 0 else "1 day left" if days == 1 else f"{days} days left"
        star = " ⭐" if r.get("radar") == "interested" else ""
        if mark_match and r.get("topic_match"):
            star += " 🎯"
        if r.get("starts"):
            st = datetime.fromisoformat(r["starts"])
            price = next((k.removeprefix("Entry: ") for k in r.get("key_points", []) if k.startswith("Entry: ")), "")
            when = f"{st:%a %d %b, %I:%M %p}".replace(" 0", " ")
            info = f"{where_of(r)} · {when}" + (f" · {price}" if price else "")
        else:
            info = f"{where_of(r)} · {r['event_source']} · closes {due:%d %b} ({left})"
        lines.append(f"\n{i}. {r['topic']}{star}\n   {info}")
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


def weekend_events(today: date | None = None) -> tuple[date, list[dict]]:
    """Saved events on the coming Saturday and Sunday (this weekend if it's already Sat/Sun)."""
    today = today or date.today()
    sat = today + timedelta(days=(5 - today.weekday()) % 7) if today.weekday() != 6 else today - timedelta(days=1)
    days = {sat.isoformat(), (sat + timedelta(days=1)).isoformat()}
    items = [r for r in open_events() if r.get("starts") and r["starts"][:10] in days and r["starts"][:10] >= today.isoformat()]
    # your topics first, then by time
    return sat, sorted(items, key=lambda r: (not r.get("topic_match"), r["starts"]))


def last_status() -> dict:
    try:
        return json.loads(STATUS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
