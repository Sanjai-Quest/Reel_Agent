"""
Reel inbox bot: share an Instagram reel to this Telegram bot and it downloads
the video plus its caption/metadata into data/reels/ for the processing worker.

Setup:
  pip install "python-telegram-bot>=21" "yt-dlp[default,curl-cffi]" python-dotenv
  .env  ->  BOT_TOKEN=...      (from @BotFather)
            OWNER_ID=...       (leave empty first; the bot will tell you your id)
            COOKIES_FILE=cookies.txt   (Instagram cookies from a spare account)
Run:
  python bot.py
"""
import asyncio
import json
import os
import http.cookiejar
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
import io

import actions
import events
import guests
import planner
import study
import welcome
from dotenv import load_dotenv
from telegram import BotCommand, BotCommandScopeChat, BotCommandScopeDefault, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.ext import (Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, TypeHandler, filters)
from yt_dlp import YoutubeDL
from yt_dlp.utils import match_filter_func

load_dotenv()
BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.getenv("OWNER_ID") or 0)
COOKIES_FILE = os.getenv("COOKIES_FILE", "cookies.txt")

DATA = Path("data")
REELS = DATA / "reels"
INBOX = DATA / "inbox.jsonl"
RESULTS = DATA / "results"
LABELS = DATA / "labels.jsonl"
REELS.mkdir(parents=True, exist_ok=True)

IG_URL = re.compile(r"https?://(?:www\.)?instagram\.com/(?:share/(?:reel/|p/)?|reel/|reels/|p/|tv/)[\w-]+")


def resolve(url: str) -> str:
    """Turn instagram.com/share/... links into the real /reel/<id> link."""
    if "/share/" not in url:
        return url
    session = requests.Session()
    session.headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
    try:
        jar = http.cookiejar.MozillaCookieJar(COOKIES_FILE)
        jar.load(ignore_discard=True, ignore_expires=True)
        session.cookies = jar
    except (OSError, http.cookiejar.LoadError):
        pass
    try:
        final = session.get(url, allow_redirects=True, timeout=20).url
    except requests.RequestException:
        return url
    match = re.search(r"instagram\.com/(?:reel|reels|p|tv)/[\w-]+", final)
    return "https://www." + match.group(0) if match else url

KINDS = [
    "hackathon_or_event", "internship_or_job", "career_advice", "coding_tutorial", "concept_explainer",
    "tool_or_repo", "course_or_resource", "ai_news", "content_creation", "productivity",
    "self_improvement", "finance", "place", "recipe", "fitness", "entertainment", "other",
]
ME_FILE = DATA / "me.md"

# one download at a time, so Instagram sees a person, not a script
download_lock = asyncio.Lock()


def log(entry: dict) -> None:
    entry["at"] = datetime.now(timezone.utc).isoformat()
    with INBOX.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")  # ascii-escaped: no raw \u2028 in the queue file


def download(url: str, limited: bool = False) -> dict:
    """limited=True (open-mode guests): refuse reels over OPEN_MAX_S seconds or OPEN_MAX_MB before downloading."""
    opts = {
        "outtmpl": str(REELS / "%(id)s.%(ext)s"),
        "format": "mp4/best",
        "writeinfojson": True,      # caption, uploader, duration -> %(id)s.info.json
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
    }
    if Path(COOKIES_FILE).exists():
        opts["cookiefile"] = COOKIES_FILE
    if limited:
        # no "?" in the filter: a reel whose length Instagram doesn't report is refused too
        opts["match_filter"] = match_filter_func(f"duration <= {guests.OPEN_MAX_S}")
        opts["max_filesize"] = guests.OPEN_MAX_MB * 1024 * 1024
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    if limited:
        file = REELS / f"{info.get('id')}.{info.get('ext', 'mp4')}"
        if not file.exists():
            (REELS / f"{info.get('id')}.info.json").unlink(missing_ok=True)
            raise ValueError(f"guests can send reels up to {guests.OPEN_MAX_S} seconds and {guests.OPEN_MAX_MB} MB. "
                             "This one is longer or bigger, or Instagram didn't say how long it is")
    return {
        "id": info.get("id"),
        "file": str(REELS / f"{info.get('id')}.{info.get('ext', 'mp4')}"),
        "caption": (info.get("description") or "")[:2000],
        "uploader": info.get("uploader"),
        "duration_s": info.get("duration"),
    }


LINK = re.compile(r"https?://[^\s<>\"]+")


def kb(rows: list[list[dict]]) -> InlineKeyboardMarkup:
    """Button rows written as dicts (shared with the worker) -> Telegram markup."""
    return InlineKeyboardMarkup([[InlineKeyboardButton(b["text"], url=b["url"]) if "url" in b
                                  else InlineKeyboardButton(b["text"], callback_data=b["callback_data"])
                                  for b in row] for row in rows])


def waiting_reels(days: int = 21) -> list[dict]:
    """Reels that asked you to comment for something and haven't got it attached yet, newest first."""
    cutoff = (datetime.now() - timedelta(days=days)).isoformat()
    out = []
    for path in RESULTS.glob("*.json"):
        try:
            r = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if r.get("comment_ask") and not r.get("resource_id") and (r.get("processed_at") or "") >= cutoff:
            out.append(r)
    return sorted(out, key=lambda r: r.get("processed_at", ""), reverse=True)


def attach(res: dict, rid: str) -> dict | None:
    record = load_result(rid)
    if not record:
        return None
    record["resource_id"] = res["id"]
    (RESULTS / f"{rid}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    res["reel_id"] = rid
    study.save(res, study.RESOURCES)
    planner.set_task(rid, "done")   # the "comment and get it" task is finished
    return record


async def ask_setup(message, res: dict) -> None:
    """Next unanswered question, or the finished plan."""
    answers = res.setdefault("setup", {})
    for key, question, options in study.setup_questions(res["kind"], ranked=bool(res.get("collection"))):
        if key not in answers:
            rows = [[{"text": label, "callback_data": f"sq:{res['id']}:{key}:{value}"}] for label, value in options]
            rows.append([{"text": "Not now", "callback_data": f"sq:{res['id']}:skip:0"}])
            intro = "How do you want to use it? " if not answers else ""
            await message.reply_text(f"{intro}{question}", reply_markup=kb(rows))
            return
    plan = study.make_plan(res, answers)
    done, total = study.progress(plan)
    days = {"all": "every day", "weekdays": "on weekdays", "slots": "on your free-slot days"}[plan["days"]]
    pace = (f"{int(plan['per_day'])} a day" if plan["per_day"] >= 1
            else "1 every 2 days" if plan["per_day"] == 0.5 else "1 a week")
    await message.reply_text(
        f"\U0001f4da Plan ready: {plan['title']}\n{total} items, {pace}, {days}, "
        f"sent at the start of your free time.\nTick them off with \u2705, or \U0001f914 for a hint. "
        "All plans: /study\n\nHere's today's:")
    items = study.today_items(plan)
    if items:
        text, rows = study.day_message(plan, items)
        plan["sent"][date.today().isoformat()] = [i["n"] for i in items]
        study.save(plan, study.PLANS)
        await message.reply_text(text, reply_markup=kb(rows), disable_web_page_preview=True)


async def take_resource(update: Update, context: ContextTypes.DEFAULT_TYPE, origin: str, reader) -> None:
    """A PDF or link from the creator's DM: read it, attach it to the reel, offer a plan."""
    msg = await update.message.reply_text("\U0001f4c4 Reading it... (a long list can take a minute)")
    try:
        text, links, _ = await asyncio.to_thread(reader)
        if len(text.strip()) < 80 and not links:
            await msg.edit_text("\U0001f4c4 I couldn't find text in it. It may be a scanned image or a page that "
                                "needs a login. If you can, send the PDF file itself.")
            return
        analysis = await asyncio.to_thread(study.analyze, text, links, origin)
    except Exception as exc:
        await msg.edit_text(f"\U0001f4c4 Couldn't read it: {str(exc)[:200]}")
        return
    res = study.save_resource(analysis, origin, len(text))
    await msg.edit_text(study.resource_text(res)[:4000], disable_web_page_preview=True)
    await finish_resource(update.message, res)


async def finish_resource(message, res: dict) -> None:
    """Attach to the reel that asked for it, then offer a plan."""
    reels = waiting_reels()
    if len(reels) == 1:
        attach(res, reels[0]["id"])
        await message.reply_text(f"\U0001f517 Attached to the reel: {reels[0].get('topic', '')}. "
                                 "It's in that reel's \U0001f4d6 Full notes now.")
    elif len(reels) > 1:
        rows = [[{"text": r.get("topic", r["id"])[:50], "callback_data": f"att:{res['id']}:{r['id']}"}]
                for r in reels[:5]]
        rows.append([{"text": "None, keep it on its own", "callback_data": f"att:{res['id']}:none"}])
        await message.reply_text("Which reel is this from?", reply_markup=kb(rows))
        return   # setup questions follow the answer
    if res["kind"] in study.PLANNABLE and res["items"]:
        await ask_setup(message, res)


POPULAR = ["Google", "Amazon", "Microsoft", "Meta", "Apple", "Zoho", "tcs", "Infosys", "Flipkart", "Adobe",
           "Uber", "Goldman Sachs", "Accenture", "Cognizant", "Walmart Labs", "Oracle"]


async def take_github(update: Update, context: ContextTypes.DEFAULT_TYPE, link: str) -> None:
    """A GitHub repo: a folder-per-company (or per-topic) collection asks which one you want; anything else is read
    from its README like a page."""
    msg = await update.message.reply_text("\U0001f4c2 Looking inside the repo...")
    try:
        info = await asyncio.to_thread(study.github_collection, link)
    except Exception as exc:
        await msg.edit_text(f"\U0001f4c2 Couldn't open the repo: {str(exc)[:200]}")
        return
    if info["mode"] == "text":
        await msg.delete()
        await take_resource(update, context, link, lambda: (info["text"], info["links"], "repo"))
        return
    res = study.collection_resource(info, link)
    names = list(res["collection"]["folders"])
    lower = {n.lower(): i for i, n in enumerate(names)}
    picks = [lower[p.lower()] for p in POPULAR if p.lower() in lower][:8]
    rows = [[{"text": names[i], "callback_data": f"gh:{res['id']}:f:{i}"}] for i in picks]
    rows.append([{"text": "\u270d\ufe0f Type a company", "callback_data": f"gh:{res['id']}:type"}])
    await msg.edit_text(f"\U0001f4c2 {info['owner']}/{info['repo']}: {len(names)} folders of interview questions "
                        f"(one per company), with how often each question is asked.\n\n"
                        "Which company are you preparing for?", reply_markup=kb(rows))


async def ask_period(message, res: dict, folder: str) -> None:
    names = list(res["collection"]["folders"])
    files = res["collection"]["folders"][folder]
    fi = names.index(folder)
    rows = [[{"text": study.period_label(f), "callback_data": f"gh:{res['id']}:p:{fi}:{k}"}] for k, f in enumerate(files)]
    await message.reply_text(f"{folder}: which time period?", reply_markup=kb(rows))


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        return
    doc = update.message.document
    if not (doc.mime_type == "application/pdf" or (doc.file_name or "").lower().endswith(".pdf")):
        await update.message.reply_text("Send me a PDF, or paste the link they DMed you.")
        return
    if (doc.file_size or 0) > 20 * 1024 * 1024:
        await update.message.reply_text("That PDF is over 20 MB, which is Telegram's limit for bots. "
                                        "Paste its link instead.")
        return
    data = bytes(await (await context.bot.get_file(doc.file_id)).download_as_bytearray())
    await take_resource(update, context, doc.file_name or "PDF", lambda: (*study.read_pdf(data), "pdf"))


async def on_study(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        return
    plans = study.all_plans()
    if not plans:
        await update.message.reply_text("No study plans yet. When a reel says \"comment PDF\", comment it, then "
                                        "send me the PDF or link they DM you. Lists and roadmaps become a daily plan.")
        return
    lines, rows = ["\U0001f4da Your study plans"], []
    for k, p in enumerate(plans, 1):
        done, total = study.progress(p)
        nxt = next((i["name"] for i in p["items"] if i["status"] == "todo"), None)
        state = "\u23f8 paused" if p["paused"] else ("\U0001f3c1 finished" if done == total else
                                                     f"\U0001f525 {study.streak(p)}-day streak")
        lines.append(f"\n{k}. {p['title']}\n   {done}/{total} done \u00b7 {state}" + (f"\n   Next: {nxt}" if nxt else ""))
        rows.append([{"text": f"\u25b6\ufe0f Today {k}", "callback_data": f"sd:today:{p['id']}"},
                     {"text": (f"\u25b6\ufe0f Resume {k}" if p["paused"] else f"\u23f8 Pause {k}"),
                      "callback_data": f"sd:{'resume' if p['paused'] else 'pause'}:{p['id']}"},
                     {"text": f"\U0001f5d1 {k}", "callback_data": f"sd:del:{p['id']}"}])
    await update.message.reply_text("\n".join(lines)[:4000], reply_markup=kb(rows))


REEL_ID = re.compile(r"instagram\.com/(?:[^/]+/)?(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)")


def already_done(url: str) -> dict | None:
    """The saved notes for this reel, if you've shared it before."""
    m = REEL_ID.search(url)
    return load_result(m.group(1)) if m else None


def already_text(r: dict) -> str:
    when = (r.get("processed_at") or "")[:10]
    try:
        when = datetime.fromisoformat(r["processed_at"]).strftime("%d %b")
    except (KeyError, ValueError):
        pass
    status = planner.load_tasks().get(r["id"], {}).get("status")
    state = {"done": "marked done", "skipped": "skipped"}.get(status, "")
    lines = [f"\U0001f501 Already in your library (notes from {when}{', ' + state if state else ''}):",
             f"{r.get('topic', '')} | {str(r.get('kind', '')).replace('_', ' ')}"]
    if r.get("tldr"):
        lines.append(f"\U0001f4a1 {r['tldr']}")
    if r.get("comment_ask") and not r.get("resource_id"):
        lines.append("\n\U0001f4e5 Still waiting for what they DM you. Paste that link (or send the PDF) here as its "
                     "own message, not the reel.")
    return "\n".join(lines)


def already_buttons(r: dict) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("\U0001f4d6 Full notes", callback_data=f"notes:{r['id']}"),
                                  InlineKeyboardButton("\U0001f504 Redo notes", callback_data=f"redo:{r['id']}")]])


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not OWNER_ID:
        await update.message.reply_text(f"Your Telegram id is {user_id}. Put it in .env as OWNER_ID and restart.")
        return
    if user_id != OWNER_ID:
        return  # ignore everyone else

    text = update.message.text or update.message.caption or ""
    waiting = context.user_data.get("gh_await")
    if waiting and text.strip() and not LINK.search(text):
        res = study.load_resource(waiting)
        found = study.match_folders(res, text) if res else []
        if not found:
            await update.message.reply_text(f"No company called \"{text.strip()}\" in that list. Try another spelling.")
            return
        context.user_data.pop("gh_await", None)
        if len(found) == 1:
            await ask_period(update.message, res, found[0])
        else:
            names = list(res["collection"]["folders"])
            rows = [[{"text": n, "callback_data": f"gh:{res['id']}:f:{names.index(n)}"}] for n in found]
            await update.message.reply_text("Which one?", reply_markup=kb(rows))
        return
    slugs = events.luma_slugs(text)
    if slugs:
        await like_events(update, slugs)
        return
    urls = [m.group(0) for m in IG_URL.finditer(text)]
    other = [u for u in LINK.findall(text) if "instagram.com" not in u]
    if not urls and other:   # a link the creator DMed you (PDF, Drive, GitHub, a page)
        link = study.clean_url(other[0].rstrip(").,"))
        if study.github_repo(link):
            await take_github(update, context, link)
        else:
            await take_resource(update, context, link, lambda: study.read_link(link))
        return
    if not urls:
        if text.strip():
            await show_search(update, context, text.strip())   # plain words = search your saved reels
        return

    for url in urls:
        await update.message.reply_text("Got it. Downloading...")
        async with download_lock:
            try:
                url = await asyncio.to_thread(resolve, url)
                existing = already_done(url)
                if existing:
                    await update.message.reply_text(already_text(existing), reply_markup=already_buttons(existing),
                                                    disable_web_page_preview=True)
                    continue
                result = await asyncio.to_thread(download, url)
                log({"url": url, "status": "downloaded", **result})
                await update.message.reply_text(
                    f"Saved {result['id']} ({result['duration_s'] or '?'} s). Queued for processing."
                )
            except Exception as exc:  # keep the link so nothing is lost
                log({"url": url, "status": "failed", "error": str(exc)[:500]})
                hint = " Cookies may have expired." if "login" in str(exc).lower() else ""
                await update.message.reply_text(f"Couldn't download it.{hint} Link kept in the inbox.")
            await asyncio.sleep(3)  # gentle pacing between downloads


# ---------- library: search, browse by kind, recent ----------

PAGE_SIZE = 8
URGENCY_TAG = {"high": "[HIGH]", "medium": "[MED]", "low": "[LOW]", "expired": "[OLD]"}


def all_results() -> list[dict]:
    items = []
    for path in RESULTS.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if str(record.get("url", "")).startswith("https://"):   # Telegram rejects bad button URLs
            items.append(record)
    return sorted(items, key=lambda r: r.get("processed_at", ""), reverse=True)


def search(query: str) -> list[dict]:
    """Simple keyword ranking: topic and tags count most, transcript least."""
    words = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 1]
    scored = []
    for r in all_results():
        fields = [
            (r.get("topic", ""), 4), (" ".join(r.get("tags", [])), 3), (r.get("kind", "").replace("_", " "), 3),
            (r.get("summary", ""), 2), (r.get("uploader", "") or "", 2),
            (" ".join(r.get("links_mentioned", [])), 2),
            (" ".join(r.get("key_points", [])), 2), (" ".join(r.get("lesson", [])), 2), (r.get("tldr", ""), 3),
            (" ".join(f"{it.get('name', '')} {it.get('detail', '')}" for it in r.get("items", [])), 2),
            (r.get("transcript", ""), 1), (r.get("caption", ""), 1), (r.get("screen_text", ""), 1),
        ]
        score = sum(weight * text.lower().count(w) for w in words for text, weight in fields)
        if score:
            scored.append((score, r))
    return [r for _, r in sorted(scored, key=lambda x: x[0], reverse=True)]


def button_label(r: dict) -> str:
    who = f" - {r['uploader']}" if r.get("uploader") else ""
    label = f"{URGENCY_TAG.get(r.get('urgency'), '')} {r.get('topic', r['id'])}{who}".strip()
    return label if len(label) <= 60 else label[:57] + "..."


def page_markup(items: list[dict], page: int, nav_key: str) -> InlineKeyboardMarkup:
    start = page * PAGE_SIZE
    rows = [[InlineKeyboardButton(button_label(r), url=r["url"])] for r in items[start:start + PAGE_SIZE]]
    pages = max(1, -(-len(items) // PAGE_SIZE))
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("\u2b05\ufe0f PREV", callback_data=f"pg:{nav_key}:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(f"NEXT [{page + 1}/{pages}] \u27a1\ufe0f", callback_data=f"pg:{nav_key}:{page + 1}"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(rows)


def items_for(nav_key: str, context: ContextTypes.DEFAULT_TYPE) -> tuple[list[dict], str]:
    """nav_key is 'q' (last search), 'r' (recent) or 'k=<kind>'."""
    if nav_key == "q":
        query = context.user_data.get("last_query", "")
        return search(query), f"\U0001f50d Results for \"{query}\""
    if nav_key == "r":
        return all_results(), "\U0001f552 Recent reels"
    kind = nav_key[2:]
    return [r for r in all_results() if r.get("kind") == kind], f"\U0001f4c2 {kind.replace('_', ' ')}"


async def show_search(update: Update, context: ContextTypes.DEFAULT_TYPE, query: str) -> None:
    context.user_data["last_query"] = query
    items, title = items_for("q", context)
    if not items:
        await update.message.reply_text(f"No saved reels match \"{query}\". Try /kinds or /recent.")
        return
    await update.message.reply_text(f"{title}: {len(items)} found", reply_markup=page_markup(items, 0, "q"))


async def on_find(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        return
    query = " ".join(context.args)
    if not query:
        await update.message.reply_text("Usage: /find rag   (or just type the words)")
        return
    await show_search(update, context, query)


async def on_recent(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        return
    items, title = items_for("r", context)
    if not items:
        await update.message.reply_text("No processed reels yet.")
        return
    await update.message.reply_text(f"{title}: {len(items)}", reply_markup=page_markup(items, 0, "r"))


async def on_kinds(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        return
    counts = {}
    for r in all_results():
        counts[r.get("kind", "other")] = counts.get(r.get("kind", "other"), 0) + 1
    if not counts:
        await update.message.reply_text("No processed reels yet.")
        return
    buttons = [InlineKeyboardButton(f"{k.replace('_', ' ')} ({n})", callback_data=f"pg:k={k}:0")
               for k, n in sorted(counts.items(), key=lambda x: -x[1])]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    await update.message.reply_text("\U0001f4da Your reels by kind:", reply_markup=InlineKeyboardMarkup(rows))


async def on_page(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    _, nav_key, page = query.data.split(":")
    items, title = items_for(nav_key, context)
    await query.answer()
    if not items:
        await query.edit_message_text("Nothing here any more.")
        return
    await query.edit_message_text(f"{title}: {len(items)}", reply_markup=page_markup(items, int(page), nav_key))


# ---------- feedback: Right / Wrong buttons under each result ----------

def load_result(rid: str) -> dict | None:
    path = RESULTS / f"{rid}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def save_label(rid: str, predicted: str, label: str) -> None:
    entry = {"id": rid, "predicted": predicted, "label": label, "correct": predicted == label,
             "at": datetime.now(timezone.utc).isoformat()}
    with LABELS.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def latest_labels() -> dict:
    labels = {}
    if LABELS.exists():
        for line in LABELS.read_text(encoding="utf-8").split("\n"):
            try:
                entry = json.loads(line)
                labels[entry["id"]] = entry   # a later correction replaces an earlier one
            except (json.JSONDecodeError, KeyError):
                continue
    return labels


def has_notes(r: dict) -> bool:
    return any(r.get(k) for k in ("lesson", "key_points", "items", "steps", "code", "for_you"))


def notes_markup(r: dict) -> InlineKeyboardMarkup | None:
    if has_notes(r):
        return InlineKeyboardMarkup([[InlineKeyboardButton("\U0001f4d6 Full notes", callback_data=f"notes:{r['id']}")]])
    return None


def related(r: dict, limit: int = 3) -> list[dict]:
    """Other saved reels on the same subject: shared tags count most, then topic words, then kind."""
    tags = {t.lower() for t in r.get("tags", [])}
    words = set(re.findall(r"[a-z0-9]{4,}", (r.get("topic", "") + " " + r.get("tldr", "")).lower()))
    scored = []
    for other in all_results():
        if other["id"] == r["id"]:
            continue
        score = 3 * len(tags & {t.lower() for t in other.get("tags", [])})
        score += 2 * len(words & set(re.findall(r"[a-z0-9]{4,}", (other.get("topic", "") + " " + other.get("tldr", "")).lower())))
        score += 1 if other.get("kind") == r.get("kind") and r.get("kind") != "other" else 0
        if score >= 3:
            scored.append((score, other))
    return [o for _, o in sorted(scored, key=lambda x: x[0], reverse=True)[:limit]]


def notes_text(r: dict) -> str:
    """Everything needed so you never have to rewatch the reel."""
    radar = r.get("source") == "events_radar"
    src = "from the listing" if radar else "from the reel"
    out = [f"\U0001f4d6 {r.get('topic', '')}"]
    if r.get("tldr"):
        out.append(f"\U0001f4a1 {r['tldr']}")
    ask = r.get("comment_ask") or (None if radar else actions.comment_ask(r))
    if ask and r.get("resource_id"):
        out.append("\u2705 You got what they sent: it's at the end of these notes")
    elif ask and r.get("guest"):
        out.append(actions.comment_line(ask).split(", then")[0])
    elif ask:
        out.append(actions.comment_line(ask))
        if not r.get("resource_id"):
            out.append("   When it arrives in your DMs (a PDF, GitHub repo or any link), paste it here as its own "
                       "message and I'll turn it into notes and a plan.")
    if r.get("lesson"):
        out += ["", "THE IDEA (from the reel)"] + [f"{i}. {p}" for i, p in enumerate(r["lesson"], 1)]
    elif r.get("summary"):
        out += ["", r["summary"]]
    if r.get("key_points"):
        out += ["", f"FACTS ({src})"] + [f"\u2022 {p}" for p in r["key_points"]]
    if r.get("items"):
        out += ["", "LISTED IN THE REEL"] + [f"{i}. {it['name']}: {it['detail']}" for i, it in enumerate(r["items"], 1)]
    if r.get("steps"):
        out += ["", "STEPS"] + [f"{i}. {s}" for i, s in enumerate(r["steps"], 1)]
    if r.get("code"):
        out += ["", "CODE (copied from the reel, check before running)", r["code"]]
    if r.get("why_it_works"):
        out += ["", "WHY IT WORKS (added context, not from the reel)", r["why_it_works"]]
    if r.get("for_you"):
        out += ["", "\U0001f3af FOR YOU", r["for_you"]]
    out += ["", f"\u27a1\ufe0f Do: {r.get('action', '')}"]
    if r.get("deadline"):
        out.append(f"Deadline: {r['deadline']} (\"{r.get('deadline_source', '')}\")")
    if r.get("links_mentioned") and not radar:
        out.append("Named in the reel: " + ", ".join(r["links_mentioned"]))
    res = study.load_resource(r["resource_id"]) if r.get("resource_id") else None
    if res:
        out += ["", "FROM WHAT THEY SENT YOU", study.resource_text(res)]
        if (study.PLANS / f"plan_{res['id'][4:]}.json").exists():
            out.append("Study plan running: /study")
    out.append(f"\U0001f517 {r.get('url', '')}")
    text = "\n".join(out)
    return text if len(text) <= 4000 else text[:3990] + "\n..."


def notes_buttons(r: dict) -> InlineKeyboardMarkup | None:
    rows = []
    extra = []
    draft = r.get("done_for_you") or {}
    if draft.get("content"):
        extra.append(InlineKeyboardButton("\u270d\ufe0f Done for you", callback_data=f"draft:{r['id']}"))
    if r.get("flashcards"):
        extra.append(InlineKeyboardButton("\U0001f9e0 Quiz me", callback_data=f"quiz:{r['id']}:0"))
    if extra:
        rows.append(extra)
    acts = []
    if r.get("deadline") or planner.slot_of(r["id"]):
        acts.append(InlineKeyboardButton("\U0001f4c5 Add to calendar", callback_data=f"ics:{r['id']}"))
    if r.get("code") or (r.get("steps") and r.get("kind") in ("coding_tutorial", "tool_or_repo", "concept_explainer")):
        acts.append(InlineKeyboardButton("\U0001f9ea Notebook", callback_data=f"nb:{r['id']}"))
    if actions.domains_in(r) or r.get("links_mentioned"):
        acts.append(InlineKeyboardButton("\U0001f6e1 Check sites", callback_data=f"site:{r['id']}"))
    if acts:
        rows.append(acts)
    ask = r.get("comment_ask") or (None if r.get("source") == "events_radar" else actions.comment_ask(r))
    if ask and str(r.get("url", "")).startswith("http"):
        rows.append([InlineKeyboardButton("\U0001f4ac Open reel to comment", url=r["url"])])
    if r.get("source") == "events_radar" and r.get("radar") == "interested":
        rows.append([InlineKeyboardButton("\U0001f4dd Registration kit", callback_data=f"kit:{r['id']}")])
    for other in related(r):
        rows.append([InlineKeyboardButton(f"\U0001f517 Related: {button_label(other)}"[:64], url=other["url"])])
    return InlineKeyboardMarkup(rows) if rows else None


def event_status(r: dict) -> str:
    """Where a starred event stands in your plan, in words."""
    if planner.load_tasks().get(r["id"], {}).get("status") == "done":
        return "\u2705 done"
    slot = planner.slot_of(r["id"])
    if slot:
        return f"\U0001f4c5 {planner.when(slot['start'])} ({slot['minutes']} min)"
    return "\u26a0\ufe0f no free slot before it closes (add time with /slots)"


def closes_text(r: dict) -> str:
    if r.get("starts"):
        st = datetime.fromisoformat(r["starts"])
        return f"happens {planner.when(st)}"
    due = datetime.strptime(r["deadline"], "%Y-%m-%d").date()
    days = (due - datetime.now().date()).days
    left = "today" if days <= 0 else "tomorrow" if days == 1 else f"in {days} days"
    return f"closes {due:%a %d %b} ({left})"


def event_buttons(r: dict) -> InlineKeyboardMarkup:
    rid = r["id"]
    rows = [[InlineKeyboardButton("\U0001f517 Open event page", url=r["url"])],
            [InlineKeyboardButton("\U0001f4dd Registration kit", callback_data=f"kit:{rid}"),
             InlineKeyboardButton("\U0001f4c5 Calendar", callback_data=f"ics:{rid}")],
            [InlineKeyboardButton("\u2705 Registered", callback_data=f"done:{rid}"),
             InlineKeyboardButton("\u21a9\ufe0f Unplan", callback_data=f"evun:{rid}")]]
    return InlineKeyboardMarkup(rows)


def planned_card(r: dict) -> str:
    return (f"\u2b50 Planned: {r.get('topic', '')}\n"
            f"{events.where_of(r)} \u00b7 {closes_text(r)}\n"
            f"Your time for it: {event_status(r).lstrip(chr(0x1f4c5)).strip()}\n\n"
            f"What to do then: {r.get('action', 'register on the event page')}. "
            "The kit has your answers ready to copy. I'll remind you when the slot starts, "
            "and again before it closes if it's still open. All starred events: /plans")


async def on_study_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    kind, a, b, *rest = query.data.split(":") + ["", ""]
    if kind == "gh":
        res = study.load_resource(a)
        if not res or not res.get("collection"):
            await query.answer("That one's gone. Send the link again.")
            return
        names = list(res["collection"]["folders"])
        if b == "type":
            context.user_data["gh_await"] = a
            await query.answer()
            await query.message.reply_text("Type the company name, e.g. Zoho or Goldman Sachs.")
            return
        if b == "f":
            await query.answer()
            await ask_period(query.message, res, names[int(rest[0])])
            return
        if b == "p":
            folder = names[int(rest[0])]
            file = res["collection"]["folders"][folder][int(rest[1])]
            await query.answer("Fetching the list...")
            try:
                res = await asyncio.to_thread(study.pick_folder, res, folder, file)
            except Exception as exc:
                await query.message.reply_text(f"Couldn't fetch it: {str(exc)[:150]}")
                return
            await query.edit_message_text(study.resource_text(res)[:4000], disable_web_page_preview=True)
            if not res["items"]:
                await query.message.reply_text("That file has no questions in it. Try another period.")
                return
            await finish_resource(query.message, res)
        return
    if kind == "att":
        res = study.load_resource(a)
        if not res:
            await query.answer("That one's gone.")
            return
        await query.answer()
        if b != "none":
            record = attach(res, b)
            await query.edit_message_text(f"\U0001f517 Attached to: {(record or {}).get('topic', b)}")
        else:
            await query.edit_message_text("Kept on its own. Find it with search or /study.")
        if res["kind"] in study.PLANNABLE and res["items"]:
            await ask_setup(query.message, res)
        return
    if kind == "sq":
        res = study.load_resource(a)
        if not res:
            await query.answer("That one's gone.")
            return
        if b == "skip":
            await query.answer()
            await query.edit_message_text("OK, no plan for now. The notes are saved; ask again any time with /study.")
            return
        res.setdefault("setup", {})[b] = rest[0]
        study.save(res, study.RESOURCES)
        await query.answer()
        label = next((lbl for key, _, opts in study.setup_questions(res["kind"], bool(res.get("collection"))) if key == b
                      for lbl, val in opts if val == rest[0]), rest[0])
        await query.edit_message_text(f"{query.message.text}  \u2192 {label}")
        await ask_setup(query.message, res)
        return
    if kind == "st":
        plan = study.load_plan(a)
        item = next((i for i in (plan or {}).get("items", []) if str(i["n"]) == b), None)
        if not item:
            await query.answer("That plan's gone.")
            return
        action = rest[0]
        if action == "hint":
            await query.answer("Thinking of a hint...")
            try:
                text = await asyncio.to_thread(study.hint, plan, item)
            except Exception as exc:
                text = f"Couldn't get a hint: {str(exc)[:150]}"
            await query.message.reply_text(text)
            return
        if action == "done":
            study.mark(plan, item["n"], "done")
            done, total = study.progress(plan)
            await query.answer(f"\u2705 Nice. {done}/{total}" + (" \U0001f3c1 All done!" if done == total else ""))
        else:
            plan["quiet_days"] = 0
            study.save(plan, study.PLANS)
            await query.answer("\u23ed It'll be first in line tomorrow.")
        # remove that item's buttons so the message shows what's left
        keep = [row for row in query.message.reply_markup.inline_keyboard
                if not any(btn.callback_data and btn.callback_data.startswith(f"st:{a}:{b}:") for btn in row)]
        try:
            await query.edit_message_reply_markup(InlineKeyboardMarkup(keep) if keep else None)
        except Exception:
            pass
        return
    if kind == "sd":
        plan = study.load_plan(b)
        if not plan:
            await query.answer("That plan's gone.")
            return
        if a in ("pause", "resume"):
            plan["paused"] = a == "pause"
            plan["quiet_days"] = 0
            study.save(plan, study.PLANS)
            await query.answer("\u23f8 Paused." if plan["paused"] else "\u25b6\ufe0f Back on.")
        elif a == "del":
            (study.PLANS / f"{plan['id']}.json").unlink(missing_ok=True)
            await query.answer("\U0001f5d1 Plan deleted (the notes stay).")
        elif a == "slow":
            plan["per_day"] = max(0.5, plan["per_day"] / 2)
            plan["quiet_days"] = 0
            study.save(plan, study.PLANS)
            await query.answer("Halved the pace.")
        elif a == "keep":
            plan["quiet_days"] = 0
            study.save(plan, study.PLANS)
            await query.answer("Keeping the pace.")
        elif a == "today":
            await query.answer()
            items = study.today_items(plan) or [i for i in plan["items"] if i["status"] == "todo"][:1]
            if not items:
                await query.message.reply_text("\U0001f3c1 Nothing left in this plan.")
                return
            text, rows = study.day_message(plan, items)
            await query.message.reply_text(text, reply_markup=kb(rows), disable_web_page_preview=True)
        return


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if update.effective_user.id != OWNER_ID:
        await query.answer()
        return
    if query.data.startswith("pg:"):
        await on_page(update, context)
        return
    if query.data.startswith(("att:", "sq:", "st:", "sd:", "gh:")):
        await on_study_button(update, context)
        return
    if query.data.startswith("gu:"):
        _, action, uid = query.data.split(":", 2)
        if action == "add":
            try:
                chat = await context.bot.get_chat(int(uid))
                name = f"@{chat.username}" if chat.username else (chat.first_name or uid)
            except Exception:
                name = uid
            guests.add(int(uid), name)
            await query.answer("Added as a guest.")
            await query.edit_message_reply_markup(None)
            await query.message.reply_text(f"\u2705 {name} can now send reels. "
                                           "Remove guests any time with /guests.")
            try:
                await context.bot.send_message(int(uid), "\u2705 You've been let in!\n\n" + guests.HELP)
            except Exception:
                pass
        elif action == "blk":
            guests.block(int(uid), load_name(int(uid)))
            await query.answer("Blocked.")
            await query.edit_message_reply_markup(None)
            await query.message.reply_text(f"\U0001f6ab Blocked {uid}. They get no replies at all now. "
                                           f"Undo with /guests unblock {uid}.")
        else:
            guests.remove(int(uid))
            await query.answer("Removed.")
            await query.edit_message_text("Guest removed. They're back to the intro note only.")
        return
    if query.data.startswith("help:"):
        key = query.data[5:]
        if key == "home":
            text, buttons = welcome.owner_start(update.effective_user.first_name or "there")
        else:
            text, buttons = welcome.help_page(key)
        await query.answer()
        try:
            await query.edit_message_text(text, reply_markup=buttons)
        except Exception:
            pass  # same text as before: Telegram refuses a no-op edit
        return
    action, rid, *rest = query.data.split(":")
    record = load_result(rid)
    if record is None:
        await query.answer("That result no longer exists.")
        return
    predicted = record["kind"]

    if action == "notes":
        await query.answer()
        await query.message.reply_text(notes_text(record), disable_web_page_preview=True,
                                       reply_markup=notes_buttons(record))
        return
    if action == "draft":
        draft = record.get("done_for_you") or {}
        await query.answer()
        await query.message.reply_text(f"\u270d\ufe0f {draft.get('title', 'Draft')} (written for you, edit before using)\n\n"
                                       f"{draft.get('content', '')}"[:4000])
        return
    if action in ("quiz", "ans"):
        cards = record.get("flashcards") or []
        n = int(rest[0]) if rest else 0
        if n >= len(cards):
            await query.answer("No more questions.")
            return
        await query.answer()
        if action == "quiz":
            await query.message.reply_text(
                f"\U0001f9e0 Q{n + 1}/{len(cards)}: {cards[n]['q']}",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Show answer", callback_data=f"ans:{rid}:{n}")]]))
        else:
            nxt = [[InlineKeyboardButton("Next question", callback_data=f"quiz:{rid}:{n + 1}")]] if n + 1 < len(cards) else []
            await query.edit_message_text(f"\U0001f9e0 Q{n + 1}/{len(cards)}: {cards[n]['q']}\n\nA: {cards[n]['a']}",
                                          reply_markup=InlineKeyboardMarkup(nxt) if nxt else None)
        return
    if action == "ics":
        data = actions.calendar_file(record, planner.slot_of(rid))
        if not data:
            await query.answer("No deadline or planned slot to add.")
            return
        await query.answer()
        await query.message.reply_document(
            InputFile(io.BytesIO(data), filename=f"{re.sub(r'[^A-Za-z0-9]+', '_', record.get('topic', rid))[:40]}.ics"),
            caption="Open this file on your phone to add it to your calendar.")
        return
    if action == "nb":
        await query.answer("Writing the notebook, a few seconds...")
        try:
            data, name = await asyncio.to_thread(actions.make_notebook, record)
        except Exception as exc:
            await query.message.reply_text(f"Couldn't make the notebook: {str(exc)[:200]}")
            return
        await query.message.reply_document(
            InputFile(io.BytesIO(data), filename=name),
            caption="Built from the reel's code and steps. Lines marked '# added' weren't in the reel. "
                    "Read it before running; open it in VS Code, Jupyter or Google Colab.")
        return
    if action == "site":
        await query.answer("Checking, a few seconds...")
        report = await asyncio.to_thread(actions.check_sites, record)
        await query.message.reply_text(report, disable_web_page_preview=True)
        return
    if action in ("evyes", "evno"):
        if action == "evno":
            events.set_radar(rid, "dismissed")
            planner.set_task(rid, "skipped")
            await query.answer("Dismissed.")
            return
        record = events.set_radar(rid, "interested") or record
        planner.set_task(rid, "todo")
        slot = planner.slot_of(rid)
        where = (f"{planner.when(slot['start'])} ({slot['minutes']} min)" if slot
                 else "no free slot before it closes (add time with /slots)")
        await query.answer(f"Planned: {where}"[:190])
        await query.message.reply_text(planned_card(record), reply_markup=event_buttons(record),
                                       disable_web_page_preview=True)
        return
    if action == "evun":
        events.set_radar(rid, "new")
        await query.answer("Unplanned. It's still in /events.")
        await query.message.reply_text(f"\u21a9\ufe0f Unplanned: {record.get('topic', '')}. "
                                       "Tap \u2b50 Plan in /events to add it back.")
        return
    if action == "redo":
        await query.answer("Downloading it again...")
        async with download_lock:
            try:
                result = await asyncio.to_thread(download, record["url"])
            except Exception as exc:
                await query.message.reply_text(f"Couldn't download it again: {str(exc)[:150]}")
                return
            (RESULTS / f"{rid}.json").unlink(missing_ok=True)   # the worker only picks up reels without notes
            log({"url": record["url"], "status": "downloaded", **result})
        await query.message.reply_text("\U0001f504 Queued again. New notes in a minute; your plan status is kept.")
        return
    if action == "kit":
        await query.answer("Writing your kit, about 10 seconds...")
        if not record.get("kit"):
            me = ME_FILE.read_text(encoding="utf-8").strip() if ME_FILE.exists() else ""
            try:
                record["kit"] = await asyncio.to_thread(actions.registration_kit, record, me)
            except Exception as exc:
                await query.message.reply_text(f"Couldn't write the kit: {str(exc)[:150]}")
                return
            (RESULTS / f"{rid}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        await query.message.reply_text(actions.kit_html(record, record["kit"]), parse_mode="HTML",
                                       reply_markup=InlineKeyboardMarkup(
                                           [[InlineKeyboardButton("\U0001f517 Open event page", url=record["url"])]]))
        return
    if action in ("done", "later", "skip"):
        title = record.get("topic", rid)
        if action == "done":
            planner.set_task(rid, "done")
            note, toast = f"\u2705 done: {title}", "Marked done."
        elif action == "skip":
            planner.set_task(rid, "skipped")
            note, toast = f"\U0001f5d1 skipped: {title}", "Skipped. It stays searchable."
        else:
            now = datetime.now()
            current = planner.window_now(planner.load_slots()[0], now)
            planner.set_task(rid, "todo", not_before=current[1] if current else now + timedelta(minutes=1))
            slot = planner.slot_of(rid, now)
            where = planner.when(slot["start"], now) if slot else "no free slot yet (add time with /slots)"
            note, toast = f"\u23ed moved: {title} -> {where}", f"Moved to {where}"
        await query.answer(toast[:190])
        try:
            await query.edit_message_text(f"{query.message.text}\n{note}", reply_markup=query.message.reply_markup)
        except Exception:
            pass  # message unchanged or too old to edit
        return
    if action == "ok":
        save_label(rid, predicted, predicted)
        await query.answer("Saved as right.")
        await query.edit_message_text(query.message.text + "\n\n\u2705 marked right",
                                      reply_markup=notes_markup(record))
    elif action == "bad":
        rows = [[InlineKeyboardButton(k.replace("_", " "), callback_data=f"fix:{rid}:{k}")
                 for k in KINDS[i:i + 2]] for i in range(0, len(KINDS), 2)]
        await query.answer()
        await query.edit_message_reply_markup(InlineKeyboardMarkup(rows))
    elif action == "fix":
        label = rest[0]
        save_label(rid, predicted, label)
        record.update({"kind": label, "kind_corrected": True})
        (RESULTS / f"{rid}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        await query.answer("Corrected.")
        await query.edit_message_text(query.message.text + f"\n\n\u270f\ufe0f corrected to: {label.replace('_', ' ')}",
                                      reply_markup=notes_markup(record))


async def on_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        return
    labels = latest_labels()
    results = [json.loads(p.read_text(encoding="utf-8")) for p in RESULTS.glob("*.json")]
    if not labels:
        await update.message.reply_text(f"{len(results)} reels processed, none rated yet. Tap Right / Wrong under a result.\n"
                                        + guests.accuracy_line())
        return
    right = sum(1 for e in labels.values() if e["correct"])
    misses = [f"- {e['predicted'].replace('_', ' ')} -> should be {e['label'].replace('_', ' ')}"
              for e in labels.values() if not e["correct"]]
    times = [r["processing_s"] for r in results if r.get("processing_s")]
    lines = [
        f"Kind accuracy: {right}/{len(labels)} = {100 * right / len(labels):.0f}%",
        f"Processed: {len(results)} reels, rated: {len(labels)}",
        f"Average time: {sum(times) / len(times):.0f} s per reel" if times else "",
        guests.accuracy_line(),
    ]
    if misses:
        lines += ["", "Mistakes:"] + misses[-10:]
    await update.message.reply_text("\n".join(l for l in lines if l is not None))


# ---------- time slots ----------

SLOTS_HELP = ("Tell me when you're free each week, for example:\n"
              "/slots weekdays 8:30pm-9:30pm, sat-sun 5pm-7pm\n"
              "/slots mon wed fri 7-8pm, sunday 10am-12pm")


async def on_slots(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        return
    text = update.message.text.partition(" ")[2].strip()
    if not text:
        slots, is_default = planner.load_slots()
        head = "Your free time (default, not set yet):" if is_default else "Your free time:"
        await update.message.reply_text(f"{head}\n{planner.describe_slots(slots)}\n\n{SLOTS_HELP}")
        return
    try:
        slots = planner.parse_slots(text)
    except ValueError as exc:
        await update.message.reply_text(f"I couldn't read that: {exc}\n\n{SLOTS_HELP}")
        return
    planner.save_slots(slots)
    p = planner.plan()
    n = len(p["assignments"])
    msg = f"Saved:\n{planner.describe_slots(slots)}\n\n{n} reel{'s' if n != 1 else ''} planned in the next 2 weeks."
    if p["unplanned"]:
        msg += f" {len(p['unplanned'])} don't fit yet."
    await update.message.reply_text(msg + " See /week.")


def plan_lines(assignments: list[dict], now: datetime, group_by_day: bool) -> list[str]:
    lines, last_day = [], None
    for a in assignments:
        day, time_ = planner.when(a["start"], now).rsplit(" ", 2)[0], planner.when(a["start"], now).split(" ")[-2:]
        if group_by_day and day != last_day:
            lines += ["", f"\U0001f4c5 {day}"]
            last_day = day
        due = f"  \u2757due {a['deadline']}" if a.get("deadline") else ""
        lines.append(f"\u2022 {' '.join(time_)}: {a['title']} ({a['minutes']} min){due}")
    return lines


async def on_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        return
    now = datetime.now()
    p = planner.plan(now)
    today = [a for a in p["assignments"] if a["start"].date() == now.date()]
    if not today:
        nxt = p["assignments"][0] if p["assignments"] else None
        tail = f"\nNext: {planner.when(nxt['start'], now)}: {nxt['title']}" if nxt else ""
        await update.message.reply_text("Nothing planned for today." + tail)
        return
    rows = [[InlineKeyboardButton(f"\U0001f4d6 {a['title']}"[:40], callback_data=f"notes:{a['id']}"),
             InlineKeyboardButton("\u2705", callback_data=f"done:{a['id']}"),
             InlineKeyboardButton("\u23ed", callback_data=f"later:{a['id']}")] for a in today]
    await update.message.reply_text("\n".join(["Today:"] + plan_lines(today, now, False)),
                                    reply_markup=InlineKeyboardMarkup(rows))


async def on_week(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        return
    now = datetime.now()
    p = planner.plan(now)
    week = [a for a in p["assignments"] if a["start"] < now + timedelta(days=7)]
    lines = ["Your next 7 days:"] + (plan_lines(week, now, True) or ["", "Nothing planned."])
    if p["unplanned"]:
        lines += ["", "\u26a0\ufe0f Doesn't fit yet:"] + [f"\u2022 {u['title']}: {u['reason']}" for u in p["unplanned"][:8]]
        lines.append("Add time with /slots, or skip some reels.")
    _, is_default = planner.load_slots()
    if is_default:
        lines += ["", "(Using default free time. Set yours with /slots.)"]
    await update.message.reply_text("\n".join(lines)[:4000])


EVENTS_HELP = ("/events  open hackathons that match you\n"
               "/events check  look for new ones now\n"
               "/events where online chennai bangalore  hackathons: online and/or these cities\n"
               "/events near chennai  Luma events around this city\n"
               "/events topics ai, ml, web, open innovation  (/events topics any = no filter)\n"
               "/events status  what each site returned last time\n"
               "/weekend  everything on Luma near you this Saturday and Sunday (sent every Friday 6 pm)")


def markup(rows: list[list[dict]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(b["text"], callback_data=b["callback_data"]) for b in row]
                                 for row in rows])


async def on_events(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        return
    sub, _, rest = update.message.text.partition(" ")[2].strip().partition(" ")
    sub, rest = sub.lower(), rest.strip()
    settings = events.load_settings()
    if sub == "where":
        words = [w.strip(",").lower() for w in rest.split() if w.strip(",")]
        if not words:
            await update.message.reply_text(events.describe_settings(settings) + "\n\n" + EVENTS_HELP)
            return
        settings["online"] = "online" in words
        settings["cities"] = [w for w in words if w != "online"]
        events.save_settings(settings)
        await update.message.reply_text("Saved.\n" + events.describe_settings(settings) + "\nRun /events check to look now.")
        return
    if sub == "near":
        city = rest.lower().strip()
        if city not in events.CITY_POINTS:
            await update.message.reply_text("Cities I know: " + ", ".join(sorted(events.CITY_POINTS)))
            return
        settings["lat"], settings["lng"] = events.CITY_POINTS[city]
        events.save_settings(settings)
        await update.message.reply_text("Saved.\n" + events.describe_settings(settings))
        return
    if sub == "topics":
        topics = [t.strip().lower() for t in rest.split(",") if t.strip()]
        settings["topics"] = [] if topics in ([], ["any"]) else topics
        events.save_settings(settings)
        await update.message.reply_text("Saved.\n" + events.describe_settings(settings))
        return
    if sub == "status":
        st = events.last_status()
        lines = [f"Last check: {st.get('at', 'never')}"] + [f"\u2022 {k}: {v}" for k, v in st.get("sources", {}).items()]
        await update.message.reply_text("\n".join(lines) + "\n\n" + events.describe_settings(settings))
        return
    if sub == "check":
        await update.message.reply_text("\U0001f4e1 Checking Devpost, Unstop, Devfolio and Luma...")
        new, status = await asyncio.to_thread(events.run)
        ok = sum(not v.startswith("failed") for v in status.values())
        head = f"{len(new)} new event{'s' if len(new) != 1 else ''} ({ok}/{len(status)} sites answered)."
        if not new:
            await update.message.reply_text(head + " Nothing new that matches you. /events shows what's open, "
                                            "/events status shows details.")
            return
        text, rows = events.digest(new, "\U0001f4e1 " + head)
        await update.message.reply_text(text, reply_markup=markup(rows), disable_web_page_preview=True)
        return
    if sub:
        await update.message.reply_text(EVENTS_HELP)
        return
    items = events.open_events()
    if not items:
        await update.message.reply_text("No open events saved yet. /events check looks now.\n\n"
                                        + events.describe_settings(settings) + "\n\n" + EVENTS_HELP)
        return
    text, rows = events.digest(items[:10], f"\U0001f4e1 Open events ({len(items)}), closing soonest first:")
    await update.message.reply_text(text + "\n\n\u2b50 = planned. /events help for settings.",
                                    reply_markup=markup(rows), disable_web_page_preview=True)


async def like_events(update: Update, slugs: list[str]) -> None:
    """Luma links you send = events you liked. Their topic shapes suggestions; their organisers are followed."""
    lines = []
    for slug in dict.fromkeys(slugs):
        try:
            item = await asyncio.to_thread(events.like, slug)
            by = item["calendar"] or ", ".join(item["hosts"])
            lines.append(f"\u2764\ufe0f {item['name']}  (by {by})")
        except Exception as exc:
            lines.append(f"\u26a0\ufe0f {slug}: couldn't read it ({str(exc)[:80]})")
    follows = ", ".join(c["name"] for c in events.load_taste()["calendars"]) or "none yet"
    await update.message.reply_text(
        "Saved as events you liked:\n" + "\n".join(lines) +
        f"\n\nFollowing: {follows}\nNew Luma events like these, and anything new from these organisers, "
        "will come in the radar. Looking now...")
    new, status = await asyncio.to_thread(events.run)
    picks = [r for r in events.open_events() if r.get("why")]
    if not picks:
        note = status.get("Your taste", "")
        await update.message.reply_text("Nothing upcoming that's close enough yet. I'll keep checking every morning."
                                        + (f"\n({note})" if note.startswith("failed") else ""))
        return
    text, rows = events.digest(picks[:10], f"\U0001f3af Upcoming events like the ones you went to ({len(picks)}):")
    await update.message.reply_text(text, reply_markup=markup(rows), disable_web_page_preview=True)


async def on_taste(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        return
    arg = update.message.text.partition(" ")[2].strip()
    if arg.lower().startswith("unfollow "):
        name = arg[9:].strip()
        await update.message.reply_text(f"Unfollowed {name}." if events.unfollow(name) else f"Not following '{name}'.")
        return
    t = events.load_taste()
    if not t["liked"]:
        await update.message.reply_text("Send me Luma links of events you went to and liked. "
                                        "I'll suggest similar ones and follow their organisers.")
        return
    lines = ["Events you liked:"] + [f"\u2022 {x['name']}" for x in t["liked"]]
    lines += ["", "Following:"] + [f"\u2022 {c['name']}" for c in t["calendars"]]
    lines += ["", "Send more Luma links to add events. /taste unfollow <name> to stop following an organiser."]
    await update.message.reply_text("\n".join(lines))


async def on_weekend(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != OWNER_ID:
        return
    await update.message.reply_text("\U0001f5d3 Looking at this weekend...")
    await asyncio.to_thread(events.run)
    sat, items = events.weekend_events()
    if not items:
        await update.message.reply_text(f"Nothing on Luma near you for {sat:%d}-{sat + timedelta(days=1):%d %b} yet. "
                                        "Try again on Friday; most events are posted in the week before.")
        return
    text, rows = events.digest(items[:12], f"\U0001f5d3 This weekend ({sat:%d %b} and "
                                           f"{sat + timedelta(days=1):%d %b}): {len(items)} events", mark_match=True)
    await update.message.reply_text(text + "\n\n\U0001f3af = matches your topics. \u2b50 Plan = RSVP reminder.",
                                    reply_markup=markup(rows), disable_web_page_preview=True)


async def on_me(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/me <text> saves who you are (used for the 'For you' and 'Done for you' parts); /me alone shows it."""
    if update.effective_user.id != OWNER_ID:
        return
    text = update.message.text.partition(" ")[2].strip()
    if not text:
        current = ME_FILE.read_text(encoding="utf-8").strip() if ME_FILE.exists() else "(not set yet)"
        await update.message.reply_text(
            "About you:\n" + current + "\n\nTo change it: /me followed by a few lines about your studies, "
            "projects, goals and what you're working towards.")
        return
    ME_FILE.write_text(text[:1500], encoding="utf-8")
    await update.message.reply_text("Saved. New reels will be tailored to this.")


async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs before every handler. Anyone who isn't the owner gets one friendly note, then nothing else runs."""
    user = update.effective_user
    if not OWNER_ID or user is None or user.id == OWNER_ID:
        return  # owner (or first-time setup): carry on to the normal handlers
    if guests.is_blocked(user.id):
        if update.callback_query:
            await update.callback_query.answer()
        raise ApplicationHandlerStop   # blocked: no reply at all
    if not guests.is_guest(user.id) and guests.mode() == "open":
        await join_open(update, context)
        message = update.effective_message
        if not (message and IG_URL.search(message.text or message.caption or "")):
            raise ApplicationHandlerStop   # they got the intro; a reel in the first message goes straight on
    if guests.is_guest(user.id):
        await guest_update(update, context)
        raise ApplicationHandlerStop
    if update.callback_query:
        await update.callback_query.answer("This is a private bot.", show_alert=False)
    elif update.effective_message:
        reply, new = welcome.first_visit_today(user.id)
        if reply:
            welcome.short_note_due(user.id)   # the full note counts as this minute's reply
            await update.effective_message.reply_text(welcome.visitor_text(context.bot_data.get("owner_name", "")),
                                                      disable_web_page_preview=True)
        elif welcome.short_note_due(user.id):
            await update.effective_message.reply_text(welcome.SHORT_NOTE, disable_web_page_preview=True)
        if reply and os.getenv("VISITOR_ALERTS", "1") != "0":   # once a day per person, with the Allow button
            who = f"@{user.username}" if user.username else (user.full_name or str(user.id))
            allow = InlineKeyboardMarkup([[InlineKeyboardButton(
                "\u2705 Let them use it", callback_data=f"gu:add:{user.id}")]])
            try:
                await context.bot.send_message(OWNER_ID, f"\U0001f440 {who} {'opened' if new else 'messaged'} your bot. They got the intro note.\n"
                                                         "Tap below to let them send reels and get notes "
                                                         f"(in their own chat, {guests.DAILY} a day, nothing "
                                                         "goes into your library).", reply_markup=allow)
            except Exception:
                pass
    raise ApplicationHandlerStop


async def on_plans(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Everything you've starred, and when each one is planned."""
    if update.effective_user.id != OWNER_ID:
        return
    tasks = planner.load_tasks()
    starred = [r for r in events.open_events() if r.get("radar") == "interested"]
    todo = [r for r in starred if tasks.get(r["id"], {}).get("status") != "done"]
    done = [r for r in starred if tasks.get(r["id"], {}).get("status") == "done"]
    now = datetime.now()
    week = [a for a in planner.plan(now)["assignments"] if a["start"] < now + timedelta(days=7)
            and not a["id"].startswith("ev_")]
    lines = ["\u2b50 Your plans", ""]
    rows = []
    if todo:
        lines.append("Starred events:")
        for i, r in enumerate(todo, 1):
            lines.append(f"\n{i}. {r.get('topic', '')}\n   {closes_text(r)}\n   {event_status(r)}")
            rows.append([InlineKeyboardButton(f"\U0001f517 {i}", url=r["url"]),
                         InlineKeyboardButton(f"\U0001f4dd Kit {i}", callback_data=f"kit:{r['id']}"),
                         InlineKeyboardButton(f"\u2705 {i}", callback_data=f"done:{r['id']}")])
    else:
        lines.append("No starred events. Tap \u2b50 Plan in /events or /weekend to add one.")
    if done:
        lines += ["", "Registered: " + ", ".join(r.get("topic", "")[:40] for r in done)]
    lines += ["", f"\U0001f3ac Reels planned in the next 7 days: {len(week)}. See /week for times."]
    await update.message.reply_text("\n".join(lines)[:4000], disable_web_page_preview=True,
                                    reply_markup=InlineKeyboardMarkup(rows) if rows else None)


async def join_open(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Open mode: anyone who opens the bot becomes a guest with the tight open-mode limits."""
    user = update.effective_user
    who = f"@{user.username}" if user.username else (user.full_name or str(user.id))
    guests.add(user.id, who, via="open")
    if update.callback_query:
        await update.callback_query.answer()
    elif update.effective_message:
        await update.effective_message.reply_text(guests.open_help(), disable_web_page_preview=True)
        welcome.short_note_due(user.id)   # starts the 10-minute wait before the help is sent again
    if os.getenv("VISITOR_ALERTS", "1") != "0" and guests.alert_allowed():   # at most 10 a day
        block_btn = InlineKeyboardMarkup([[InlineKeyboardButton("\U0001f6ab Block", callback_data=f"gu:blk:{user.id}")]])
        try:
            await context.bot.send_message(
                OWNER_ID, f"\U0001f44b {who} started trying your bot (open mode: {guests.limit_text()}, "
                          f"nothing goes into your library). /guests to see everyone.",
                reply_markup=block_btn)
        except Exception:
            pass


def guest_in_flight(user_id: int) -> bool:
    """A guest reel that's downloaded but not processed yet (open-mode guests get one at a time)."""
    if not INBOX.exists():
        return False
    for line in INBOX.read_text(encoding="utf-8").split("\n"):   # not splitlines(): captions can hold \u2028
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("guest") == user_id and entry.get("status") == "downloaded" and entry.get("id"):
            if not guests.result_path(user_id, entry["id"]).exists():
                return True
    return False


def guest_card_markup(record: dict, rated: bool = False) -> InlineKeyboardMarkup:
    has_cal = actions.calendar_file(record, None) is not None
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, url=d[4:]) if d.startswith("url:")
                                  else InlineKeyboardButton(t, callback_data=d) for t, d in row]
                                 for row in guests.card_rows(record, has_cal, rated)])


async def guest_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Everything a guest can do: share reels, read their notes, see help."""
    user = update.effective_user
    open_guest = guests.is_open_guest(user.id)
    flood = None if guests.muted(user.id) else guests.flood(user.id)
    if guests.muted(user.id) or flood:
        if update.callback_query:
            await update.callback_query.answer()
        if flood == "mute":
            guests.mute(user.id)
            if update.effective_message:
                await update.effective_message.reply_text("That's a lot of messages. I'll ignore this chat for a day.")
        return   # muted or flooding: nothing else runs
    if update.callback_query:
        query = update.callback_query
        action, _, rest = query.data.partition(":")
        rid, _, label = rest.partition(":")
        record = guests.load_result(user.id, rid) if action in ("gn", "gcal", "gok", "gbad", "gfix") else None
        if action in ("gn", "gcal", "gok", "gbad", "gfix") and record is None:
            await query.answer("That result no longer exists.")
            return
        if action == "gn":
            await query.answer()
            await query.message.reply_text(notes_text(record), disable_web_page_preview=True)
            return
        if action == "gcal":
            data = actions.calendar_file(record, None)
            if not data:
                await query.answer("No deadline or event date in this reel.")
                return
            await query.answer()
            await query.message.reply_document(
                InputFile(io.BytesIO(data), filename=f"{re.sub(r'[^A-Za-z0-9]+', '_', record.get('topic', rid))[:40]}.ics"),
                caption="Open this file on your phone to add it to your calendar. It reminds you before the date.")
            return
        if action in ("gok", "gfix"):
            if action == "gfix" and label not in KINDS:
                await query.answer()
                return
            guests.save_label(user.id, rid, record["kind"], label or record["kind"])
            note = "\n\n\u2705 marked right, thanks"
            if action == "gfix":
                record.update({"kind": label, "kind_corrected": True})
                guests.save_result(user.id, record)
                note = f"\n\n\u270f\ufe0f corrected to: {label.replace('_', ' ')}, thanks"
            await query.answer("Thanks, that helps.")
            try:
                await query.edit_message_text(query.message.text + note, disable_web_page_preview=True,
                                              reply_markup=guest_card_markup(record, rated=True))
            except Exception:
                pass  # too old to edit
            return
        if action == "gbad":
            rows = [[InlineKeyboardButton(k.replace("_", " "), callback_data=f"gfix:{rid}:{k}")
                     for k in KINDS[i:i + 2]] for i in range(0, len(KINDS), 2)]
            await query.answer("Which kind is it?")
            await query.edit_message_reply_markup(InlineKeyboardMarkup(rows))
            return
        await query.answer("Guests can share reels and read notes; the rest is for the owner.")
        return
    message = update.effective_message
    if not message:
        return
    text = message.text or message.caption or ""
    urls = [m.group(0) for m in IG_URL.finditer(text)]
    if not urls:
        command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        if command in ("/help", "/start"):   # asked for directly: always answer (flood control above still applies)
            welcome.short_note_due(user.id, every_s=600)
            await message.reply_text(guests.open_help() if open_guest else guests.HELP, disable_web_page_preview=True)
            return
        if command:
            await message.reply_text("That command is only for the owner. Send me an Instagram reel link, "
                                     "or /help to see how it works.")
            return
        # help again at most every 10 minutes, so chatting at the bot gets little back
        if welcome.short_note_due(user.id, every_s=600):
            await message.reply_text(guests.open_help() if open_guest else guests.HELP, disable_web_page_preview=True)
        return
    for url in urls[:1] if open_guest else urls[:3]:
        if open_guest:
            reason = guests.open_refusal(user.id)
            if reason:
                if reason != "busy" or guests.tell_busy_once(user.id):
                    await message.reply_text(guests.refusal_text(reason, welcome.REPO_URL), disable_web_page_preview=True)
                return
            if guest_in_flight(user.id):
                await message.reply_text("Your last reel is still being worked on. Send the next one after its notes arrive.")
                return
        elif guests.used_today(user.id) >= guests.DAILY:
            await message.reply_text(f"That's {guests.DAILY} reels today, the daily limit for guests. "
                                     "Send more tomorrow.")
            return
        await message.reply_text("Got it. Downloading...")
        async with download_lock:
            try:
                guests.note_try(user.id)   # counted before Instagram is asked, so failed tries count too
                url = await asyncio.to_thread(resolve, url)
                m = REEL_ID.search(url)
                done = guests.load_result(user.id, m.group(1)) if m else None
                if done:
                    await message.reply_text(f"\U0001f501 You sent this one before: {done.get('topic', '')}",
                                             reply_markup=guest_card_markup(done, rated=True))
                    continue
                result = await asyncio.to_thread(download, url, open_guest)
                log({"url": url, "status": "downloaded", "chat_id": user.id, "guest": user.id, **result})
                guests.count_one(user.id)
                wait = " Reels from the owner go first, so it may take a little longer." if open_guest else ""
                await message.reply_text("Queued. Your notes will appear here in a minute or two." + wait)
            except Exception as exc:
                await message.reply_text(f"Couldn't download that one: {str(exc)[:150]}")


async def on_guests(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Guests, the mode, and today's open-mode use. /guests open | approval | block <id> | unblock <id>"""
    if update.effective_user.id != OWNER_ID:
        return
    args = [a.lower() for a in (context.args or [])]
    if args and args[0] in guests.MODES:
        guests.set_mode(args[0])
        await update.message.reply_text(
            f"\U0001f513 Open mode on. Anyone who opens the bot can try it: {guests.limit_text()}, "
            f"up to {guests.OPEN_MAX_S} s, at most {guests.OPEN_DAY_CAP} downloads a day "
            "for everyone together. Your reels always go first." if args[0] == "open" else
            "\U0001f512 Approval mode on. New visitors get the intro note and you get a button to let them in. "
            "People who already joined stay guests; remove them below if you want.")
        return
    if len(args) == 2 and args[0] in ("block", "unblock") and args[1].lstrip("-").isdigit():
        uid = int(args[1])
        if args[0] == "block":
            guests.block(uid, load_name(uid))
            await update.message.reply_text("\U0001f6ab Blocked. They get no replies at all now.")
        else:
            await update.message.reply_text("Unblocked." if guests.unblock(uid) else "They weren't blocked.")
        return
    current, today = guests.load(), date.today().isoformat()
    owner_let_in = {k: g for k, g in current.items() if g.get("via") != "open"}
    open_ones = sorted(((k, g) for k, g in current.items() if g.get("via") == "open"),
                       key=lambda kg: kg[1].get("added", ""), reverse=True)
    mode = guests.mode()
    lines = [f"Mode: {mode}. " + (f"Anyone can try it ({guests.limit_text()})."
                                  if mode == "open" else "People need you to let them in."),
             f"Open-mode downloads today: {guests.open_tries_today()}/{guests.OPEN_DAY_CAP}.",
             "Switch: /guests open or /guests approval. Block by id: /guests block <id>.", ""]
    rows = []
    if owner_let_in:
        lines.append(f"Let in by you ({guests.DAILY} a day each):")
        for uid, g in owner_let_in.items():
            lines.append(f"\u2022 {g['name']}: {g.get('count', {}).get(today, 0)} today")
            rows.append([InlineKeyboardButton(f"\U0001f6ab Remove {g['name'][:30]}", callback_data=f"gu:del:{uid}")])
    if open_ones:
        lines.append(f"\nTrying it in open mode: {len(open_ones)}" + (" (newest 15)" if len(open_ones) > 15 else ""))
        for uid, g in open_ones[:15]:
            lines.append(f"\u2022 {g['name']} ({uid}): {g.get('total', 0)}{'/' + str(guests.OPEN_TOTAL) if guests.OPEN_TOTAL else ''} reels")
            rows.append([InlineKeyboardButton(f"\U0001f6ab Block {g['name'][:30]}", callback_data=f"gu:blk:{uid}")])
    if not owner_let_in and not open_ones:
        lines.append("No guests yet.")
    blocked = guests.settings()["blocked"]
    if blocked:
        lines.append(f"\nBlocked: {len(blocked)}. Unblock with /guests unblock <id>.")
    await update.message.reply_text("\n".join(lines)[:4000], reply_markup=InlineKeyboardMarkup(rows[:40]) if rows else None)


def load_name(uid: int) -> str:
    return guests.load().get(str(uid), {}).get("name", str(uid))


async def on_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not OWNER_ID:
        await update.message.reply_text(f"Your Telegram id is {update.effective_user.id}. "
                                        "Put it in .env as OWNER_ID and restart.")
        return
    text, buttons = welcome.owner_start(update.effective_user.first_name or "there")
    await update.message.reply_text(text, reply_markup=buttons)


async def set_menu(app: Application) -> None:
    try:
        await app.bot.set_my_short_description(welcome.SHORT_DESCRIPTION)
        await app.bot.set_my_description(welcome.DESCRIPTION)
    except Exception as exc:
        print(f"couldn't set bot description: {exc}")
    if OWNER_ID:
        try:
            app.bot_data["owner_name"] = (await app.bot.get_chat(OWNER_ID)).first_name or ""
        except Exception:
            app.bot_data["owner_name"] = ""
    # Everyone else sees only /help in the "/" menu; the full list is shown in the owner's chat alone.
    try:
        await app.bot.set_my_commands([BotCommand("help", "How to use this bot")], scope=BotCommandScopeDefault())
    except Exception as exc:
        print(f"couldn't set the guest menu: {exc}")
    if not OWNER_ID:
        return
    await app.bot.set_my_commands(scope=BotCommandScopeChat(OWNER_ID), commands=[
        BotCommand("help", "How this bot works, and setup"),
        BotCommand("plans", "Starred events and when they're planned"),
        BotCommand("study", "Your study plans and progress"),
        BotCommand("guests", "Guests, open or approval mode, block someone"),
        BotCommand("today", "What's planned today"),
        BotCommand("week", "Your plan for the next 7 days"),
        BotCommand("slots", "Set your free time, e.g. /slots weekdays 8:30pm-9:30pm"),
        BotCommand("events", "Open hackathons and events that match you"),
        BotCommand("weekend", "What's on near you this Saturday and Sunday"),
        BotCommand("taste", "Events you liked and organisers you follow"),
        BotCommand("recent", "Latest processed reels"),
        BotCommand("kinds", "Browse reels by kind"),
        BotCommand("find", "Search saved reels, e.g. /find rag"),
        BotCommand("stats", "Accuracy and speed"),
        BotCommand("me", "Tell the agent about you (for tailored notes)"),
    ])


def main() -> None:
    app = Application.builder().token(BOT_TOKEN).post_init(set_menu).build()
    app.add_handler(TypeHandler(Update, gate), group=-1)
    app.add_handler(CommandHandler(["start", "help"], on_start))
    app.add_handler(CommandHandler("plans", on_plans))
    app.add_handler(CommandHandler("study", on_study))
    app.add_handler(CommandHandler("guests", on_guests))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(CommandHandler("stats", on_stats))
    app.add_handler(CommandHandler("find", on_find))
    app.add_handler(CommandHandler("recent", on_recent))
    app.add_handler(CommandHandler("kinds", on_kinds))
    app.add_handler(CommandHandler("me", on_me))
    app.add_handler(CommandHandler("slots", on_slots))
    app.add_handler(CommandHandler("today", on_today))
    app.add_handler(CommandHandler("week", on_week))
    app.add_handler(CommandHandler("events", on_events))
    app.add_handler(CommandHandler("weekend", on_weekend))
    app.add_handler(CommandHandler("taste", on_taste))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, on_message))
    print("Bot running. Send a reel link, or type words to search. Ctrl+C to stop.")
    app.run_polling(allowed_updates=["message", "callback_query"])  # long polling: no public URL needed


if __name__ == "__main__":
    main()
