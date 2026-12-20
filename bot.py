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
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)
from yt_dlp import YoutubeDL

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
    "hackathon_or_event", "internship_or_job", "coding_tutorial", "concept_explainer",
    "tool_or_repo", "course_or_resource", "place", "recipe", "fitness", "entertainment", "other",
]

# one download at a time, so Instagram sees a person, not a script
download_lock = asyncio.Lock()


def log(entry: dict) -> None:
    entry["at"] = datetime.now(timezone.utc).isoformat()
    with INBOX.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def download(url: str) -> dict:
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
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    return {
        "id": info.get("id"),
        "file": str(REELS / f"{info.get('id')}.{info.get('ext', 'mp4')}"),
        "caption": (info.get("description") or "")[:2000],
        "uploader": info.get("uploader"),
        "duration_s": info.get("duration"),
    }


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not OWNER_ID:
        await update.message.reply_text(f"Your Telegram id is {user_id}. Put it in .env as OWNER_ID and restart.")
        return
    if user_id != OWNER_ID:
        return  # ignore everyone else

    text = update.message.text or update.message.caption or ""
    urls = [m.group(0) for m in IG_URL.finditer(text)]
    if not urls:
        if text.strip():
            await show_search(update, context, text.strip())   # plain words = search your saved reels
        return

    for url in urls:
        await update.message.reply_text("Got it. Downloading...")
        async with download_lock:
            try:
                url = await asyncio.to_thread(resolve, url)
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
            (" ".join(r.get("key_points", [])), 2),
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
        for line in LABELS.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
                labels[entry["id"]] = entry   # a later correction replaces an earlier one
            except (json.JSONDecodeError, KeyError):
                continue
    return labels


def notes_markup(r: dict) -> InlineKeyboardMarkup | None:
    if r.get("key_points") or r.get("items") or r.get("steps") or r.get("code"):
        return InlineKeyboardMarkup([[InlineKeyboardButton("\U0001f4d6 Full notes", callback_data=f"notes:{r['id']}")]])
    return None


def notes_text(r: dict) -> str:
    """Everything needed so you never have to rewatch the reel."""
    out = [f"\U0001f4d6 {r.get('topic', '')}", r.get("summary", "")]
    if r.get("key_points"):
        out += ["", "Key points:"] + [f"\u2022 {p}" for p in r["key_points"]]
    if r.get("items"):
        out += ["", "Listed in the reel:"] + [f"{i}. {it['name']}: {it['detail']}" for i, it in enumerate(r["items"], 1)]
    if r.get("steps"):
        out += ["", "Steps:"] + [f"{i}. {s}" for i, s in enumerate(r["steps"], 1)]
    if r.get("code"):
        out += ["", "Code (copied from the reel, check before running):", r["code"]]
    out += ["", f"Do: {r.get('action', '')}"]
    if r.get("deadline"):
        out.append(f"Deadline: {r['deadline']} (\"{r.get('deadline_source', '')}\")")
    if r.get("links_mentioned"):
        out.append("Named in the reel: " + ", ".join(r["links_mentioned"]))
    out.append(f"\U0001f517 {r.get('url', '')}")
    text = "\n".join(out)
    return text if len(text) <= 4000 else text[:3990] + "\n..."


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if update.effective_user.id != OWNER_ID:
        await query.answer()
        return
    if query.data.startswith("pg:"):
        await on_page(update, context)
        return
    action, rid, *rest = query.data.split(":")
    record = load_result(rid)
    if record is None:
        await query.answer("That result no longer exists.")
        return
    predicted = record["kind"]

    if action == "notes":
        await query.answer()
        await query.message.reply_text(notes_text(record), disable_web_page_preview=True)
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
        await update.message.reply_text(f"{len(results)} reels processed, none rated yet. Tap Right / Wrong under a result.")
        return
    right = sum(1 for e in labels.values() if e["correct"])
    misses = [f"- {e['predicted'].replace('_', ' ')} -> should be {e['label'].replace('_', ' ')}"
              for e in labels.values() if not e["correct"]]
    times = [r["processing_s"] for r in results if r.get("processing_s")]
    lines = [
        f"Kind accuracy: {right}/{len(labels)} = {100 * right / len(labels):.0f}%",
        f"Processed: {len(results)} reels, rated: {len(labels)}",
        f"Average time: {sum(times) / len(times):.0f} s per reel" if times else "",
    ]
    if misses:
        lines += ["", "Mistakes:"] + misses[-10:]
    await update.message.reply_text("\n".join(l for l in lines if l is not None))


async def set_menu(app: Application) -> None:
    await app.bot.set_my_commands([
        BotCommand("recent", "Latest processed reels"),
        BotCommand("kinds", "Browse reels by kind"),
        BotCommand("find", "Search saved reels, e.g. /find rag"),
        BotCommand("stats", "Accuracy and speed"),
    ])


def main() -> None:
    app = Application.builder().token(BOT_TOKEN).post_init(set_menu).build()
    app.add_handler(CommandHandler("stats", on_stats))
    app.add_handler(CommandHandler("find", on_find))
    app.add_handler(CommandHandler("recent", on_recent))
    app.add_handler(CommandHandler("kinds", on_kinds))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, on_message))
    print("Bot running. Send a reel link, or type words to search. Ctrl+C to stop.")
    app.run_polling(allowed_updates=["message", "callback_query"])  # long polling: no public URL needed


if __name__ == "__main__":
    main()
