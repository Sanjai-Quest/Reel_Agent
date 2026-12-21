"""
First impressions: what people see when they open the bot.

  - Telegram's "What can this bot do?" screen (before anyone presses Start)
  - /start and /help for the owner: a setup checklist and a short guide with buttons
  - visitors (anyone who isn't OWNER_ID): one friendly note explaining what this is and where the code lives,
    instead of silence. The owner gets a one-line heads-up the first time someone new opens it.
"""
import json
import os
from datetime import date
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import events
import planner

DATA = Path("data")
ME_FILE = DATA / "me.md"
VISITORS = DATA / "visitors.json"
REPO_URL = os.getenv("REPO_URL", "https://github.com/Sanjai-Quest/Reel_Agent")

SHORT_DESCRIPTION = "Share an Instagram reel, get notes you never have to rewatch, planned into your free time."

DESCRIPTION = (
    "Reel Agent turns saved Instagram reels into things you actually use.\n\n"
    "Share a reel and it reads the screen, listens to the audio, and sends back notes good enough that "
    "you never rewatch it: the idea, every tool or link it names, steps, code, deadlines.\n\n"
    "Then it plans each one into your free time, reminds you, and finds hackathons and tech events "
    "near you.\n\n"
    "This is a personal agent: it works for its owner only."
)


# ---------- owner ----------

def checklist() -> list[tuple[str, bool, str]]:
    """(label, done, how) for the three things that make it yours."""
    slots_set = not planner.load_slots()[1]
    me_set = ME_FILE.exists() and ME_FILE.read_text(encoding="utf-8").strip() != ""
    taste_set = bool(events.load_taste()["liked"])
    return [
        ("Tell it your free time", slots_set, "/slots weekdays 8:30pm-9:30pm, sat-sun 5pm-7pm"),
        ("Tell it about you", me_set, "/me final-year AI student, building agents, job hunting"),
        ("Show it events you liked", taste_set, "paste Luma links of events you went to"),
    ]


def owner_start(first_name: str) -> tuple[str, InlineKeyboardMarkup]:
    items = checklist()
    done = sum(ok for _, ok, _ in items)
    lines = [f"Hi {first_name}! This is your Reel Agent.", "",
             "Share any Instagram reel here (Share \u2192 Telegram \u2192 this bot, or paste the link). "
             "A minute later you get notes good enough to never rewatch it, and it goes into your plan.", ""]
    if done < len(items):
        lines.append(f"Setup ({done}/{len(items)} done):")
        for label, ok, how in items:
            mark = "\u2705" if ok else "\u2b1c"
            hint = "" if ok else "\n     \u2192 " + how
            lines.append(f"{mark} {label}{hint}")
        lines.append("")
    else:
        lines += ["Setup is complete \u2705", ""]
    lines.append("Tap a button to learn more, or just share a reel.")
    return "\n".join(lines), owner_buttons()


def owner_buttons() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("\U0001f3ac What happens to a reel", callback_data="help:flow"),
         InlineKeyboardButton("\U0001f4c5 Planning", callback_data="help:plan")],
        [InlineKeyboardButton("\U0001f4e1 Events", callback_data="help:events"),
         InlineKeyboardButton("\U0001f50e Finding things", callback_data="help:find")],
        [InlineKeyboardButton("\U0001f4cb All commands", callback_data="help:all")],
    ])


HELP = {
    "flow": (
        "\U0001f3ac What happens to a reel\n\n"
        "1. You share it. The bot downloads it and says \"Queued\".\n"
        "2. A live checklist shows the work: reading text on screen, listening to the audio, writing notes.\n"
        "3. The result card: topic, kind, a one-line TL;DR, what to do, any deadline it found, "
        "and when it's planned.\n\n"
        "Buttons on the card:\n"
        "\U0001f4d6 Full notes: the idea, facts, every item it lists, steps, code, why it works, what it means for you\n"
        "\u2705 Done / \u23ed Later / \U0001f5d1 Skip: update your plan\n"
        "\U0001f44d / \U0001f44e: tell it whether the kind was right (it keeps score in /stats)\n\n"
        "Under Full notes: \u270d\ufe0f a ready draft, \U0001f9e0 quiz, \U0001f4c5 add to calendar, "
        "\U0001f9ea notebook for code reels, \U0001f6e1 check the sites it names, \U0001f517 related reels.\n\n"
        "Deadlines are only kept if the exact words appear in the reel, and links it invents are marked "
        "[unverified link], so what you read is what the reel said."
    ),
    "plan": (
        "\U0001f4c5 Planning\n\n"
        "Every reel worth acting on is fitted into your free time: deadlines first, then urgency, then oldest.\n\n"
        "/slots shows or changes your free time, e.g. /slots weekdays 8:30pm-9:30pm, sat-sun 5pm-7pm\n"
        "/today and /week show the plan\n\n"
        "8:00 am: a morning message with today's plan and upcoming deadlines.\n"
        "At the start of each slot: a reminder with what's planned.\n"
        "Later moves a reel to your next slot. Nothing is ever submitted or registered for you."
    ),
    "events": (
        "\U0001f4e1 Events\n\n"
        "Every morning it checks Devpost, Unstop, Devfolio and Luma for hackathons and events that match you "
        "(online, or near your city).\n"
        "Friday 6 pm: everything on near you this weekend.\n\n"
        "\u2b50 Plan fits one into your slots before it closes; \u2716 hides it.\n"
        "Paste Luma links of events you went to and it follows those organisers and picks similar events.\n\n"
        "/events  open ones   /events check  look now\n"
        "/weekend  this Saturday and Sunday   /taste  what it learned"
    ),
    "find": (
        "\U0001f50e Finding things\n\n"
        "Type any words (no slash) to search every reel you've saved: \"rag\", \"resume tips\", \"hackathon\".\n"
        "/recent  latest reels   /kinds  browse by kind (tools, courses, jobs...)\n"
        "/stats  how often it got the kind right, and how fast it is"
    ),
    "all": (
        "\U0001f4cb All commands\n\n"
        "Share a reel or paste a link  \u2192 notes + plan\n"
        "Type words  \u2192 search your reels\n"
        "Paste a Luma link  \u2192 teach it events you like\n"
        "Send a PDF or link  \u2192 notes, and a daily study plan for lists\n\n"
        "/today  today's plan\n"
        "/study  study plans from PDFs and lists\n"
        "/week  next 7 days\n"
        "/slots  your free time\n"
        "/events  hackathons and events for you\n"
        "/weekend  this weekend near you\n"
        "/taste  events you liked, organisers you follow\n"
        "/recent  latest reels\n"
        "/kinds  browse by kind\n"
        "/find  search, e.g. /find rag\n"
        "/stats  accuracy and speed\n"
        "/me  tell it about you, for tailored notes\n"
        "/help  this guide"
    ),
}


def help_page(key: str) -> tuple[str, InlineKeyboardMarkup]:
    back = InlineKeyboardMarkup([[InlineKeyboardButton("\u2b05\ufe0f Back", callback_data="help:home")]])
    return HELP.get(key, HELP["all"]), back


# ---------- visitors ----------

def visitor_text(owner_name: str) -> str:
    who = owner_name or "its owner"
    return (
        f"\U0001f44b Hi! This is Reel Agent, a personal AI agent built by {who}.\n\n"
        "What it does: you share an Instagram reel, and it reads the screen, listens to the audio and writes "
        "notes good enough that you never need to rewatch it. Then it plans each reel into your free time, "
        "sends reminders, and finds hackathons and tech events near you.\n\n"
        f"It's {who}'s personal agent, so it won't answer here unless {who} lets you in as a guest "
        "(then you can send reels and get notes in this chat).\n\n"
        f"Want to see how it's built, or run your own? The code is here:\n{REPO_URL}"
    )


SHORT_NOTE = ("\U0001f512 This is a private bot, so I can't process that yet. The owner can let you in as a guest.\n"
              f"Want your own Reel Agent? The code and setup steps are here: {REPO_URL}")
_last_short: dict[int, float] = {}


def short_note_due(user_id: int, every_s: int = 60) -> bool:
    """A one-line reply to each later message, at most once a minute per person (so spam gets little back)."""
    import time
    now = time.time()
    if now - _last_short.get(user_id, 0) < every_s:
        return False
    _last_short[user_id] = now
    return True


def first_visit_today(user_id: int) -> tuple[bool, bool]:
    """(reply now, never seen before). One note per visitor per day, so spam gets one answer."""
    try:
        seen = json.loads(VISITORS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        seen = {}
    key, today = str(user_id), date.today().isoformat()
    new = key not in seen
    if seen.get(key) == today:
        return False, False
    seen[key] = today
    DATA.mkdir(exist_ok=True)
    VISITORS.write_text(json.dumps(seen), encoding="utf-8")
    return True, new
