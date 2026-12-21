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


# ---------- 4. registration kit for a starred event ----------

KIT_SCHEMA = {"type": "object", "properties": {
    "short_bio": {"type": "string"},
    "why_join": {"type": "string"},
    "idea_pitches": {"type": "array", "items": {"type": "string"}},
    "team_names": {"type": "array", "items": {"type": "string"}},
    "skills": {"type": "string"},
    "checklist": {"type": "array", "items": {"type": "string"}},
}, "required": ["short_bio", "why_join", "idea_pitches", "team_names", "skills", "checklist"],
    "additionalProperties": False}

KIT_PROMPT = """You prepare a registration kit so a student can sign up for an event in two minutes of copy-paste.

ABOUT THE STUDENT (the only facts you may use about them):
{me}

THE EVENT:
{event}

Write:
- short_bio: 2 sentences, first person, plain and specific. Only facts from ABOUT THE STUDENT. If something
  needed is missing, write [fill in: what] instead of inventing it.
- why_join: 2-3 sentences, first person, tied to this event's themes and the student's real interests.
- idea_pitches: 3 one-line project ideas that fit the event's themes and the student's skills.
- team_names: 3 short team names, not cringe.
- skills: one comma-separated line of the student's skills relevant here (only ones in ABOUT THE STUDENT).
- checklist: 3-5 short things to check before registering (team size, eligibility, deadline, fee, rules),
  phrased as questions to check on the event page. Don't claim facts about the event you weren't given.
Plain language. No buzzwords like "passionate", "leverage", "cutting-edge"."""


def registration_kit(record: dict, about_me: str) -> dict:
    if not GROQ_API_KEY:
        raise RuntimeError("needs GROQ_API_KEY in .env")
    event = "\n".join([record.get("topic", ""), record.get("summary", "")] + (record.get("key_points") or []))
    prompt = KIT_PROMPT.format(me=about_me or "(nothing yet: use [fill in: ...] for personal details)", event=event)
    body = {"model": GROQ_MODEL, "messages": [{"role": "user", "content": prompt}], "temperature": 0.3,
            "reasoning_effort": "low",
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "kit", "strict": True, "schema": KIT_SCHEMA}}}
    r = requests.post(f"{GROQ_URL}/chat/completions", headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                      json=body, timeout=90)
    if not r.ok:
        raise RuntimeError(f"Groq {r.status_code}: {r.text[:150]}")
    return json.loads(r.json()["choices"][0]["message"]["content"])


def kit_html(record: dict, kit: dict) -> str:
    """Telegram HTML: each answer in <code> so one tap copies it."""
    from html import escape
    def e(text: str) -> str:
        return escape(text, quote=False)
    out = [f"\U0001f4dd <b>Registration kit: {e(record.get('topic', ''))}</b>",
           "Tap any grey block to copy it.", "",
           "<b>Short bio</b>", f"<code>{e(kit['short_bio'])}</code>", "",
           "<b>Why do you want to join?</b>", f"<code>{e(kit['why_join'])}</code>", "",
           "<b>Skills</b>", f"<code>{e(kit['skills'])}</code>", "",
           "<b>Idea pitches</b>"] + [f"{i}. <code>{e(p)}</code>" for i, p in enumerate(kit["idea_pitches"][:3], 1)]
    out += ["", "<b>Team names</b>", " \u00b7 ".join(f"<code>{e(t)}</code>" for t in kit["team_names"][:3]), "",
            "<b>Check on the page before you submit</b>"] + [f"\u2610 {e(c)}" for c in kit["checklist"][:5]]
    if "[fill in" in " ".join([kit["short_bio"], kit["why_join"], kit["skills"]]):
        out += ["", "Some parts say [fill in]. Tell me more with /me and tap the kit again for a better one."]
    return "\n".join(out)[:4000]


# ---------- 5. "comment PDF to get it" reels ----------

_Q = "[\"\u201c\u201d'\u2018\u2019]"
_ASK_PATTERNS = [
    ("comment", re.compile(rf"\bcomment(?:\s+(?:the\s+word|below|down|with|it))?\s*[:\-]?\s*({_Q}?)([A-Za-z0-9#]{{2,20}})\1?", re.I)),
    ("comment", re.compile(rf"\b(?:type|drop|write|leave|say)\s+({_Q}?)([A-Za-z0-9]{{2,20}})\1?\s+(?:in|below|down)\s+(?:the\s+)?comments?", re.I)),
    ("dm", re.compile(rf"\b(?:dm|message)\s+me\s+({_Q}?)([A-Za-z0-9]{{2,20}})\1?", re.I)),
]
_NOT_KEYWORDS = {"below", "down", "your", "the", "and", "for", "if", "with", "this", "that", "what", "which", "me",
                 "on", "here", "now", "yes", "it", "to", "a", "an", "us", "in", "my", "any", "below:", "let"}
_DELIVERY = re.compile(r"\b(send|sent|dm|inbox|get|link|pdf|free|guide|resource|notes|roadmap|template|list|access)\b", re.I)


def comment_ask(record: dict) -> dict | None:
    """{'mode': 'comment'|'dm', 'keyword': 'PDF'} if the reel asks you to comment/DM a word to receive something."""
    for text in (record.get("caption") or "", record.get("screen_text") or "", record.get("transcript") or ""):
        for mode, pattern in _ASK_PATTERNS:
            for m in pattern.finditer(text):
                quoted, word = m.group(1), m.group(2).strip("#")
                if word.lower() in _NOT_KEYWORDS:
                    continue
                around = text[max(0, m.start() - 80): m.end() + 120]
                if quoted or word.isupper() or mode == "dm" or _DELIVERY.search(around):
                    return {"mode": mode, "keyword": word.upper() if len(word) <= 12 else word}
    return None


def comment_line(ask: dict) -> str:
    if ask["mode"] == "dm":
        return f"\U0001f511 DM \"{ask['keyword']}\" to the creator to get it"
    return f"\U0001f511 Comment \"{ask['keyword']}\" on the reel to get it (their bot DMs it to you)"


FIND_PROMPT = """An Instagram reel offers a resource that viewers only get by commenting or DMing a keyword.
Find a public place to get the same resource WITHOUT commenting: the creator's website, link-in-bio page
(Linktree, Beacons, Stan, bio.link), GitHub, Gumroad (free), Notion, Google Drive, or a blog post with the same content.

Reel creator: {uploader}
Reel caption: {caption}
What the reel is about: {topic} - {summary}
Keyword they ask for: {keyword}

Search the web. Then answer with up to 4 lines, each exactly in this form:
URL | what it is | same / probably same / related
Only include URLs you actually found in search results. If you found nothing reliable, answer exactly: NONE"""


def find_elsewhere(record: dict, ask: dict) -> list[dict]:
    """Groq Compound searches the web; every URL is then opened to make sure it exists."""
    if not GROQ_API_KEY:
        raise RuntimeError("needs GROQ_API_KEY in .env")
    prompt = FIND_PROMPT.format(uploader=record.get("uploader") or "?", caption=(record.get("caption") or "")[:600],
                                topic=record.get("topic", ""), summary=record.get("summary", ""),
                                keyword=ask["keyword"])
    # Groq's built-in browser search on GPT-OSS (Compound was shut down in Sept 2026).
    # No structured output with this tool, so the answer is plain lines that get parsed below.
    body = {"model": os.getenv("GROQ_SEARCH_MODEL", "openai/gpt-oss-120b"),
            "messages": [{"role": "user", "content": prompt}], "temperature": 0,
            "reasoning_effort": "low", "tool_choice": "required", "tools": [{"type": "browser_search"}]}
    r = requests.post(f"{GROQ_URL}/chat/completions", headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                      json=body, timeout=120)
    if r.status_code == 429:
        raise RuntimeError("Groq's search limit is used up for now. Try later, or use the comment route.")
    if not r.ok:
        raise RuntimeError(f"Groq {r.status_code}: {r.text[:150]}")
    answer = r.json()["choices"][0]["message"].get("content") or ""
    answer = re.sub(r"\u3010[^\u3011]*\u3011", "", answer)   # drop citation markers like 【2†L6-L10】
    found = []
    for line in answer.splitlines():
        m = re.search(r"(https?://[^\s|)>\]]+)\s*\|\s*([^|]+?)\s*\|\s*(same|probably same|related)", line, re.I)
        if not m:
            continue
        url = m.group(1).rstrip(".,")
        if "instagram.com" in url or any(f["url"] == url for f in found):
            continue
        try:
            check = requests.get(url, timeout=12, allow_redirects=True, stream=True,
                                 headers={"User-Agent": "Mozilla/5.0"})
            ok = check.status_code < 400
            check.close()
        except requests.RequestException:
            ok = False
        if ok:
            found.append({"url": url, "what": m.group(2).strip()[:120], "match": m.group(3).lower()})
    return found[:4]
