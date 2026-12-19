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
import re
import http.cookiejar
import requests
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, ContextTypes, MessageHandler, filters
from yt_dlp import YoutubeDL

load_dotenv()
BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.getenv("OWNER_ID") or 0)
COOKIES_FILE = os.getenv("COOKIES_FILE", "cookies.txt")

DATA = Path("data")
REELS = DATA / "reels"
INBOX = DATA / "inbox.jsonl"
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
        await update.message.reply_text("No Instagram link found in that message.")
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


def main() -> None:
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.TEXT | filters.CAPTION, on_message))
    print("Bot running. Send a reel link in Telegram. Ctrl+C to stop.")
    app.run_polling(allowed_updates=["message"])  # long polling: no public URL needed


if __name__ == "__main__":
    main()
