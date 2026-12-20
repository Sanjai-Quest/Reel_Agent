"""
"Do it for me" actions, triggered from the buttons under a reel's full notes.

- calendar_file(record):  .ics with the deadline (all day, reminder the day before) and the planned slot
- make_notebook(record):  a Jupyter notebook built from the reel's code and steps (Groq writes it, you run it)
- check_sites(record):    for websites named in the reel: domain age (RDAP, free, no key) and whether HTTPS works
"""
import json
import os
import re
import uuid
from datetime import date, datetime, timedelta

import requests
from dotenv import load_dotenv

load_dotenv()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_URL = "https://api.groq.com/openai/v1"
DOMAIN = re.compile(r"\b((?:[a-z0-9-]+\.)+(?:com|ai|io|net|org|dev|app|co|in|gg|xyz|me|so|sh|tech|site|tools))\b", re.I)


# ---------- 1. calendar ----------

def _ics_text(value: str) -> str:
    return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def calendar_file(record: dict, slot: dict | None) -> bytes | None:
    """An .ics your phone's calendar can import. Times are local (no time zone), like your slots."""
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    title = record.get("topic") or "Saved reel"
    desc = _ics_text(f"{record.get('tldr') or record.get('summary', '')}\nDo: {record.get('action', '')}\n{record.get('url', '')}")
    events = []
    try:
        deadline = datetime.strptime(record.get("deadline") or "", "%Y-%m-%d").date()
    except ValueError:
        deadline = None
    if record.get("starts"):  # a meetup: the event itself, at its real time
        start = datetime.fromisoformat(record["starts"])
        end = datetime.fromisoformat(record["ends"]) if record.get("ends") else start + timedelta(hours=2)
        where = next((k.split(": ", 1)[1] for k in record.get("key_points", [])
                      if k.startswith(("Address: ", "Where: "))), "")
        events.append(["BEGIN:VEVENT", f"UID:{uuid.uuid4()}@reel-agent", f"DTSTAMP:{stamp}",
                       f"DTSTART:{start:%Y%m%dT%H%M%S}", f"DTEND:{end:%Y%m%dT%H%M%S}",
                       f"SUMMARY:{_ics_text(title)}", f"LOCATION:{_ics_text(where)}", f"DESCRIPTION:{desc}",
                       "BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_ics_text(title)} in 2 hours",
                       "TRIGGER:-PT2H", "END:VALARM", "END:VEVENT"])
        deadline = None  # the event day is the deadline; one entry is enough
    if deadline:
        events.append(["BEGIN:VEVENT", f"UID:{uuid.uuid4()}@reel-agent", f"DTSTAMP:{stamp}",
                       f"DTSTART;VALUE=DATE:{deadline:%Y%m%d}", f"DTEND;VALUE=DATE:{deadline + timedelta(days=1):%Y%m%d}",
                       f"SUMMARY:{_ics_text('DEADLINE: ' + title)}", f"DESCRIPTION:{desc}",
                       "BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_ics_text(title)} is due tomorrow",
                       "TRIGGER:-P1D", "END:VALARM", "END:VEVENT"])
    if slot:
        events.append(["BEGIN:VEVENT", f"UID:{uuid.uuid4()}@reel-agent", f"DTSTAMP:{stamp}",
                       f"DTSTART:{slot['start']:%Y%m%dT%H%M%S}", f"DTEND:{slot['end']:%Y%m%dT%H%M%S}",
                       f"SUMMARY:{_ics_text(title)}", f"DESCRIPTION:{desc}",
                       "BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_ics_text(title)}",
                       "TRIGGER:-PT10M", "END:VALARM", "END:VEVENT"])
    if not events:
        return None
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Reel Agent//EN", "CALSCALE:GREGORIAN"]
    for event in events:
        lines += event
    lines.append("END:VCALENDAR")
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


# ---------- 2. notebook ----------

NOTEBOOK_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "requirements": {"type": "array", "items": {"type": "string"}},
        "cells": {"type": "array", "items": {
            "type": "object",
            "properties": {"type": {"type": "string", "enum": ["markdown", "code"]}, "content": {"type": "string"}},
            "required": ["type", "content"], "additionalProperties": False}},
    },
    "required": ["title", "requirements", "cells"],
    "additionalProperties": False,
}

NOTEBOOK_PROMPT = """Turn this saved Instagram reel into a small Jupyter notebook the student can run to try it himself.
Rules:
- Follow the reel's own code and steps. Keep its library names, function names and approach.
- You may fill gaps so it actually runs (imports, sample data, missing glue). Mark every line you added that was
  NOT in the reel with a trailing comment "# added".
- Start with a markdown cell: what this notebook does, in 2-3 sentences, and that it was generated from a reel.
- Then a code cell with "%pip install ..." for the requirements (skip if none).
- Then short markdown + code cells, one per step. End with a markdown cell "What to try next" (2-3 ideas).
- Never include API keys, passwords or calls to paid services without a placeholder like "YOUR_API_KEY".
- Keep it small: at most 12 cells.

REEL TOPIC: {topic}
SUMMARY: {summary}
STEPS FROM THE REEL:
{steps}
CODE FROM THE REEL:
{code}
LESSON:
{lesson}
"""


def make_notebook(record: dict) -> tuple[bytes, str]:
    if not GROQ_API_KEY:
        raise RuntimeError("needs GROQ_API_KEY in .env")
    prompt = NOTEBOOK_PROMPT.format(
        topic=record.get("topic", ""), summary=record.get("summary", ""),
        steps="\n".join(f"{i}. {s}" for i, s in enumerate(record.get("steps") or [], 1)) or "(none)",
        code=record.get("code") or "(none)",
        lesson="\n".join(f"- {p}" for p in record.get("lesson") or []) or "(none)")
    body = {"model": GROQ_MODEL, "messages": [{"role": "user", "content": prompt}], "temperature": 0,
            "reasoning_effort": "low",
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "notebook", "strict": True, "schema": NOTEBOOK_SCHEMA}}}
    r = requests.post(f"{GROQ_URL}/chat/completions", headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                      json=body, timeout=90)
    if not r.ok:
        raise RuntimeError(f"Groq {r.status_code}: {r.text[:150]}")
    spec = json.loads(r.json()["choices"][0]["message"]["content"])
    cells = []
    for cell in spec["cells"][:14]:
        source = cell["content"].splitlines(keepends=True)
        if cell["type"] == "code":
            cells.append({"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [], "source": source})
        else:
            cells.append({"cell_type": "markdown", "metadata": {}, "source": source})
    nb = {"nbformat": 4, "nbformat_minor": 5, "cells": cells,
          "metadata": {"kernelspec": {"name": "python3", "display_name": "Python 3", "language": "python"},
                       "language_info": {"name": "python"}}}
    name = re.sub(r"[^A-Za-z0-9]+", "_", spec.get("title") or record.get("topic") or "reel").strip("_")[:50] or "reel"
    return json.dumps(nb, indent=1).encode("utf-8"), f"{name}.ipynb"


# ---------- 3. site check ----------

def domains_in(record: dict) -> list[str]:
    text = " ".join(record.get("links_mentioned") or []) + " " + (record.get("caption") or "") + " " + \
           (record.get("screen_text") or "")
    found = []
    for d in DOMAIN.findall(text):
        d = d.lower().removeprefix("www.")
        if d not in found and not d.endswith(("instagram.com", "t.me", "linktr.ee")):
            found.append(d)
    return found[:5]


def _registered(domain: str) -> date | None:
    base = ".".join(domain.split(".")[-2:])
    try:
        r = requests.get(f"https://rdap.org/domain/{base}", timeout=15)
        if not r.ok:
            return None
        for event in r.json().get("events", []):
            if event.get("eventAction") == "registration":
                return datetime.fromisoformat(event["eventDate"].replace("Z", "+00:00")).date()
    except (requests.RequestException, ValueError, KeyError):
        return None
    return None


def _https_ok(domain: str) -> tuple[bool, str]:
    try:
        r = requests.get(f"https://{domain}", timeout=12, allow_redirects=True)
        final = r.url.split("/")[2] if "://" in r.url else domain
        return True, final
    except requests.exceptions.SSLError:
        return False, "certificate problem"
    except requests.RequestException:
        return False, "doesn't load"


def check_sites(record: dict) -> str:
    domains = domains_in(record)
    names = [n for n in record.get("links_mentioned") or [] if not DOMAIN.search(n)]
    lines = ["\U0001f6e1 Site check"]
    if not domains:
        lines.append("The reel doesn't give a web address I can check.")
    for d in domains:
        reg = _registered(d)
        ok, where = _https_ok(d)
        if reg:
            age_days = (date.today() - reg).days
            age = f"{age_days // 365} years" if age_days >= 365 else f"{age_days // 30} months" if age_days >= 60 else f"{age_days} days"
            flag = "\u26a0\ufe0f very new domain, be careful" if age_days < 180 else "\u2705 established domain"
            lines.append(f"\u2022 {d}: registered {reg:%b %Y} ({age} ago), {flag}")
        else:
            lines.append(f"\u2022 {d}: registration date not available")
        lines.append(f"   HTTPS: {'works' + (f', goes to {where}' if where != d else '') if ok else where}")
    if names:
        lines += ["", "Named without a web address: " + ", ".join(names[:6]),
                  "Search the exact name and use the official site, not a link from comments or DMs."]
    lines += ["", "This only checks the domain itself. Never enter passwords or card details on a site you found "
                  "through a reel until you've confirmed it's the official one."]
    return "\n".join(lines)
