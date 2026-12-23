"""
Reel worker: picks up reels the bot downloaded, works out what each one is,
and messages you the result on Telegram with Right / Wrong buttons.

For every new reel in data/inbox.jsonl:
  1. ffprobe/ffmpeg  -> duration, 16 kHz audio, 3 frames
  2. faster-whisper  -> transcript
  3. OCR on a frame every ~2 s -> on-screen text (lists, code, titles that are never spoken)
     enough speech or on-screen text: text only; otherwise transcript + 3 frames
  4. online + GROQ_API_KEY: Groq (whisper-large-v3-turbo + gpt-oss-120b), seconds per reel
     offline, no key, a quiet reel that needs frames, or any Groq error: local Ollama qwen3.5:4b
  5. full notes (key points, every listed item, steps, code) so you never need to rewatch
     code checks: deadline quoted from the reel, no invented links/domains/items/code
  6. urgency scored in code, saved to data/results/<id>.json, sent to Telegram

Run:  python worker.py   (or let run_all.py start it)
"""
import base64
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import wave
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import actions
import events
import guests
import planner
import study
import requests
from dotenv import load_dotenv

load_dotenv()
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
LOCAL_MODEL = os.getenv("LOCAL_MODEL", "qwen3.5:4b")
WHISPER_SIZE = os.getenv("WHISPER_SIZE", "small")
WHISPER_DEVICE = os.getenv("WHISPER_DEVICE", "cpu")   # set to "cuda" once the GPU libraries work
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_WHISPER = os.getenv("GROQ_WHISPER", "whisper-large-v3-turbo")
GROQ_URL = "https://api.groq.com/openai/v1"
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
# tried in order until one works on your key (model names change often; override in .env)
GEMINI_MODELS = [m.strip() for m in os.getenv(
    "GEMINI_MODEL", "gemini-3.6-flash,gemini-3.5-flash,gemini-flash-latest,gemini-3.5-flash-lite").split(",") if m.strip()]
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_MAX_MB = 15          # inline video limit we allow; bigger reels are shrunk first
GEMINI_TIMEOUT_S = 90       # free tier can be slow; past this, hand the reel to Groq
GEMINI_BUDGET_S = int(os.getenv("GEMINI_BUDGET_S", "100"))   # all Gemini tries together; then Groq takes over
# which engine goes first when both keys are set: "groq" (fast, default) or "gemini" (watches the video)
PRIMARY = os.getenv("PRIMARY", "groq").strip().lower()
_gemini_blocked = ""        # set when Google refuses the key itself; Gemini is skipped until restart
# CLOUD=1 (set on the Azure server): Groq only, no Ollama or local Whisper (too big for 1 GB RAM).
# If Groq is down, the reel waits and is retried instead of falling back to a local model.
CLOUD = os.getenv("CLOUD", "0") == "1"
KEEP_VIDEOS = os.getenv("KEEP_VIDEOS", "0" if CLOUD else "1") == "1"
TALKING_WORDS = 40          # at or above this many spoken words, skip images
SCREEN_WORDS = 15           # or this many words of on-screen text
OCR_MAX_FRAMES = 8          # one frame every ~2 s, at most this many
OCR_WIDTH = 480             # smaller frames read faster; reel text is large
OCR_BUDGET_S = 40           # stop reading the screen after this long, keep what was found
POLL_SECONDS = 20

DIGEST_TIME = os.getenv("DIGEST_TIME", "08:00")   # morning plan message (sent once, before noon)
EVENTS_TIME = os.getenv("EVENTS_TIME", "09:00")   # events radar check, once a day (0 = off)
WEEKEND_TIME = os.getenv("WEEKEND_TIME", "fri 18:00")  # "this weekend in your city" list (0 = off)
DATA = Path("data")
INBOX = DATA / "inbox.jsonl"
RESULTS = DATA / "results"
RESULTS.mkdir(parents=True, exist_ok=True)

KINDS = [
    "hackathon_or_event", "internship_or_job", "career_advice", "coding_tutorial", "concept_explainer",
    "tool_or_repo", "course_or_resource", "ai_news", "content_creation", "productivity",
    "self_improvement", "finance", "place", "recipe", "fitness", "entertainment", "other",
]
ME_FILE = DATA / "me.md"     # who you are, set with /me in Telegram; used for the "For you" section
DEFAULT_ME = "Final-year B.Tech AI & Data Science student in India, preparing for placements."

# field order matters: the model writes the content first and picks a kind after
ITEM = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "detail": {"type": "string"}},
    "required": ["name", "detail"],
    "additionalProperties": False,
}
DRAFT = {
    "type": "object",
    "properties": {"title": {"type": "string"}, "content": {"type": "string"}},
    "required": ["title", "content"],
    "additionalProperties": False,
}
CARD = {
    "type": "object",
    "properties": {"q": {"type": "string"}, "a": {"type": "string"}},
    "required": ["q", "a"],
    "additionalProperties": False,
}

SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "tldr": {"type": "string"},
        "topic": {"type": "string"},
        "lesson": {"type": "array", "items": {"type": "string"}},
        "key_points": {"type": "array", "items": {"type": "string"}},
        "items": {"type": "array", "items": ITEM},
        "steps": {"type": "array", "items": {"type": "string"}},
        "code": {"type": ["string", "null"]},
        "why_it_works": {"type": "string"},
        "for_you": {"type": "string"},
        "done_for_you": DRAFT,
        "flashcards": {"type": "array", "items": CARD},
        "kind": {"type": "string", "enum": KINDS},
        "action": {"type": "string"},
        "deadline": {"type": ["string", "null"]},
        "deadline_source": {"type": ["string", "null"]},
        "effort_minutes": {"type": "integer"},
        "links_mentioned": {"type": "array", "items": {"type": "string"}},
        "tags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "tldr", "topic", "lesson", "key_points", "items", "steps", "code",
                 "why_it_works", "for_you", "done_for_you", "flashcards", "kind", "action",
                 "deadline", "deadline_source", "effort_minutes", "links_mentioned", "tags"],
    "additionalProperties": False,
}

PROMPT = """You are a sharp friend who watched a saved Instagram reel so the user doesn't have to.
Turn it into a lesson he can use. After reading it he should NEVER need to rewatch the reel.

WHO THE USER IS:
{me}

Two kinds of content, never mixed:
A) FROM THE REEL (summary, tldr, lesson, key_points, items, steps, code, deadline, links):
   use ONLY the caption, transcript, on-screen text and frames below. Never add facts from your own knowledge.
B) ADDED BY YOU (why_it_works, for_you, done_for_you, flashcards): general knowledge and your own writing
   are allowed here, but never invent statistics, studies, quotes, prices or URLs.
Never write a URL or domain that is not written in the reel, in any field.
Ignore filler: "follow for more", "comment X", "link in bio", "save this", "share with a friend".
On-screen text comes from OCR and may have small spelling errors; fix obvious ones, never invent words.

Fill every field:
- summary: at most 2 short sentences, what the reel actually says or shows.
- tldr: one sentence, the single most useful takeaway, written as advice ("Raise a question, answer it, raise the next").
- topic: 2-6 words.
- lesson: teach the reel's idea fully, 3-10 bullets, in the order that makes it click. Rebuild any example or story
  step by step (do not compress it into one line). Explain each step plainly. Empty list only if the reel has no idea to teach.
- key_points: hard facts the reel states: numbers, names, prices, claims, warnings. Empty list if none beyond the lesson.
- items: EVERY tool, website, video, book, course, repo, model, exercise, ingredient or place the reel lists,
  each with name (as written) and detail (what it is / why it was mentioned, one line). Empty list if none.
- steps: the ordered steps if the reel teaches a process (install, build, apply, cook, train). Empty list if none.
- code: code or terminal commands shown or spoken, copied as closely as possible. null if none.
- why_it_works: 1-3 sentences of background on why the idea works or matters. Empty string if nothing useful to add.
- for_you: 1-3 sentences applying it to THIS user's life, projects or goals above. Concrete, name his projects when relevant.
  Empty string if it truly does not apply.
- done_for_you: do the work for him when the reel suggests a task: a ready-to-use draft, template, checklist, prompt,
  study plan or starter code, tailored to him (title + content, content up to ~150 words). Empty title and content if nothing fits.
- flashcards: 1-2 question/answer pairs that test the core idea. Empty list for pure entertainment.
- kind: one of the allowed values. Decide it from what the reel is about; frames only add detail.
- action: one concrete next step for him (e.g. "Post the draft on LinkedIn this week", "Run the code in a notebook").
  Never suggest commenting, liking, following or DMing the creator. If the reel only gives the resource "on comment",
  suggest searching for the named items instead.
- deadline: YYYY-MM-DD only if an explicit date appears in the caption, transcript or on-screen text, else null. Today is {today}.
- deadline_source: copy the exact words that state the deadline, else null.
- effort_minutes: honest estimate to act on it.
- links_mentioned: URLs, repo or site names copied exactly as written in the reel. Never add .com or guess a URL. Empty list if none.
- tags: 2-5 lowercase tags.

CAPTION (by {uploader}):
{caption}

TRANSCRIPT:
{transcript}

ON-SCREEN TEXT (OCR):
{screen}
"""

DOMAIN = re.compile(r"\b[\w-]+(?:\.[\w-]+)*\.(?:com|ai|io|net|org|dev|app|co|in|gg|xyz|me)\b", re.I)

_whisper = None


def run(cmd: list[str]) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, check=True,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()


def duration_of(video: Path) -> float:
    try:
        return float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(video)]))
    except (subprocess.CalledProcessError, ValueError):
        return 0.0


def extract_frames(video: Path, seconds: float, out_dir: Path) -> list[str]:
    points = [seconds * f for f in (0.2, 0.5, 0.8)] if seconds > 0 else [1.0]
    frames = []
    for i, t in enumerate(points):
        out = out_dir / f"frame{i}.jpg"
        try:
            run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(video),
                 "-frames:v", "1", "-vf", "scale=512:-2", str(out)])
            frames.append(base64.b64encode(out.read_bytes()).decode())
        except subprocess.CalledProcessError:
            pass
    return frames


_ocr = None
_ocr_missing = False


def screen_text(video: Path, seconds: float, out_dir: Path, on_frame=None) -> str:
    """OCR a frame every ~2 s and keep each distinct line once, in order of appearance.

    Frames that look the same as the last one read are skipped, and reading stops after
    OCR_BUDGET_S seconds. on_frame(done, total) is called after each frame for the progress bar.
    """
    global _ocr, _ocr_missing
    if _ocr_missing or seconds <= 0:
        return ""
    if _ocr is None:
        try:
            from rapidocr_onnxruntime import RapidOCR
        except ImportError:
            _ocr_missing = True
            print("  (on-screen text skipped: pip install rapidocr_onnxruntime)")
            return ""
        _ocr = RapidOCR()
    n = max(1, min(OCR_MAX_FRAMES, int(seconds // 2)))
    shots = out_dir / "ocr"
    shots.mkdir(exist_ok=True)
    try:
        run(["ffmpeg", "-y", "-v", "error", "-i", str(video), "-vf",
             f"fps={n / seconds:.4f},scale={OCR_WIDTH}:-2", str(shots / "s%02d.jpg")])
    except subprocess.CalledProcessError:
        return ""
    import cv2  # installed with rapidocr
    images = sorted(shots.glob("s*.jpg"))
    lines, seen, last_thumb, started = [], set(), None, time.time()
    for done, img in enumerate(images, 1):
        if on_frame:
            on_frame(done, len(images))
        if time.time() - started > OCR_BUDGET_S:
            print(f"  ocr budget reached after {done - 1}/{len(images)} frames")
            break
        thumb = cv2.resize(cv2.imread(str(img), cv2.IMREAD_GRAYSCALE), (96, 160)).astype("float32")
        if last_thumb is not None and float((abs(thumb - last_thumb) > 30).mean()) < 0.003:
            continue  # same slide as before (under 0.3% of pixels changed), nothing new to read
        last_thumb = thumb
        found, _ = _ocr(str(img))
        for _box, text, score in found or []:
            key = re.sub(r"[^a-z0-9]", "", text.lower())
            if float(score) >= 0.6 and len(key) >= 3 and key not in seen:
                seen.add(key)
                lines.append(text.strip())
    return "\n".join(lines)[:4000]


def groq_headers() -> dict:
    return {"Authorization": f"Bearer {GROQ_API_KEY}"}


def transcribe_local(wav: Path) -> str:
    global _whisper
    if _whisper is None:
        from faster_whisper import WhisperModel
        _whisper = WhisperModel(WHISPER_SIZE, device=WHISPER_DEVICE, compute_type="int8")
    # read the WAV ourselves: faster-whisper's own file loader breaks with newer PyAV versions
    with wave.open(str(wav), "rb") as w:
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    segments, _ = _whisper.transcribe(audio, vad_filter=True)
    return " ".join(s.text.strip() for s in segments)


def transcribe_groq(wav: Path) -> str:
    with wav.open("rb") as f:
        r = requests.post(f"{GROQ_URL}/audio/transcriptions", headers=groq_headers(),
                          files={"file": ("audio.wav", f, "audio/wav")},
                          data={"model": GROQ_WHISPER, "temperature": "0"}, timeout=90)
    if not r.ok:
        raise RuntimeError(f"Groq whisper {r.status_code}: {r.text[:200]}")
    return r.json()["text"].strip()


def transcribe(video: Path, out_dir: Path) -> tuple[str, str]:
    """Returns (transcript, engine)."""
    wav = out_dir / "audio.wav"
    try:
        run(["ffmpeg", "-y", "-v", "error", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000", str(wav)])
    except subprocess.CalledProcessError:
        return "", "none"  # reel has no audio track
    if GROQ_API_KEY:
        try:
            return transcribe_groq(wav), "groq"
        except Exception as exc:
            if CLOUD:
                raise RuntimeError(f"Groq couldn't transcribe it ({str(exc)[:80]})")
            print(f"  groq whisper failed, using local: {exc}")
    return transcribe_local(wav), "local"


_ctx = threading.local()   # .chat (Telegram chat to answer) and .guest (guest user id) for the reel in hand


def current_chat() -> int:
    return getattr(_ctx, "chat", OWNER_ID)


def about_me() -> str:
    if getattr(_ctx, "guest", None):
        return guests.GUEST_ME   # guests never get notes written from the owner's profile
    try:
        text = ME_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    return text[:1500] or DEFAULT_ME


def build_prompt(caption: str, uploader: str, transcript: str, screen: str = "") -> str:
    return PROMPT.format(today=date.today().isoformat(), uploader=uploader or "unknown", me=about_me(),
                         caption=caption[:2000] or "(none)", transcript=transcript[:6000] or "(no speech)",
                         screen=screen[:4000] or "(none)")


def ask_groq(caption: str, uploader: str, transcript: str, model: str = GROQ_MODEL, screen: str = "") -> dict:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": build_prompt(caption, uploader, transcript, screen)}],
        "temperature": 0,
        "reasoning_effort": "low",
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "reel", "strict": True, "schema": SCHEMA}},
    }
    for attempt in range(3):
        r = requests.post(f"{GROQ_URL}/chat/completions", headers=groq_headers(), json=body, timeout=90)
        if r.status_code != 429:
            break
        # free tier limit (tokens per minute): wait as Groq asks instead of falling back to the slower local model
        wait = re.search(r"try again in ([\d.]+)s", r.text)
        seconds = min(60.0, float(r.headers.get("retry-after") or (wait.group(1) if wait else 20)) + 1)
        print(f"  groq rate limit, waiting {seconds:.0f} s (try {attempt + 1}/3)")
        time.sleep(seconds)
    if not r.ok:
        raise RuntimeError(f"Groq {r.status_code}: {r.text[:200]}")
    return json.loads(r.json()["choices"][0]["message"]["content"])


def ask_local(caption: str, uploader: str, transcript: str, frames: list[str], model: str = LOCAL_MODEL,
              screen: str = "") -> dict:
    prompt = build_prompt(caption, uploader, transcript, screen)
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt, "images": frames}],
        "format": SCHEMA,
        "think": False,          # routine extraction: no long reasoning on a laptop CPU
        "stream": False,
        "keep_alive": "5m",
        "options": {"temperature": 0, "num_ctx": 12288, "num_thread": 6},
    }
    r = requests.post(f"{OLLAMA_URL}/api/chat", json=body, timeout=600)
    r.raise_for_status()
    return json.loads(r.json()["message"]["content"])


def words_of(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{3,}", text.lower()))


def check_deadline(record: dict, text: str) -> dict:
    """Keep a deadline only if its quoted source really appears in the reel's text."""
    source = (record.get("deadline_source") or "").strip().lower()
    valid_date = True
    try:
        datetime.strptime(record.get("deadline") or "", "%Y-%m-%d")
    except ValueError:
        valid_date = False
    if not (source and source in text.lower() and valid_date):
        record["deadline"], record["deadline_source"] = None, None
    return record


def check_links(record: dict, text: str) -> dict:
    """Keep only names/URLs that really appear in the reel's text (no guessed domains)."""
    record["links_mentioned"] = [x for x in record.get("links_mentioned", []) if x.strip().lower() in text.lower()]
    return record


def check_items(record: dict, text: str) -> dict:
    """Drop listed items whose name isn't in the reel (OCR typos allowed: 60% of the name's words must match)."""
    reel_words, kept = words_of(text), []
    for item in record.get("items", []):
        name_words = words_of(item.get("name", ""))
        if not name_words:
            if item.get("name", "").strip().lower() in text.lower():
                kept.append(item)
        elif len(name_words & reel_words) / len(name_words) >= 0.6:
            kept.append(item)
    record["items"] = kept
    return record


def check_code(record: dict, text: str) -> dict:
    """Keep code only if most of its identifiers really appear in the reel (no code written from memory)."""
    code = record.get("code") or ""
    tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", code)
    if not tokens:
        record["code"] = None
        return record
    reel_tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", text))
    if sum(t in reel_tokens for t in tokens) / len(tokens) < 0.5:
        record["code"] = None
    return record


def check_text_fields(record: dict, text: str) -> dict:
    """Remove domains the model invented anywhere in the notes (not written in the reel)."""
    low = text.lower()

    def clean(value: str) -> str:
        for d in DOMAIN.findall(value or ""):
            if d.lower() not in low:
                value = value.replace(d, "[unverified link]")
        return value

    if any(d.lower() not in low for d in DOMAIN.findall(record.get("action") or "")):
        names = ", ".join(record.get("links_mentioned") or [])
        suffix = (": " + names) if names else ""
        record["action"] = "Look up the sites named in the reel" + suffix + " before signing up."
    for field in ("summary", "tldr", "why_it_works", "for_you"):
        record[field] = clean(record.get(field, ""))
    for field in ("lesson", "key_points", "steps"):
        record[field] = [clean(p) for p in record.get(field, [])]
    for item in record.get("items", []):
        item["detail"] = clean(item.get("detail", ""))
    draft = record.get("done_for_you") or {}
    record["done_for_you"] = {"title": clean(draft.get("title", "")), "content": clean(draft.get("content", ""))}
    for card in record.get("flashcards", []):
        card["q"], card["a"] = clean(card.get("q", "")), clean(card.get("a", ""))
    return record


# ---------- Gemini: watches the video itself (picture + sound), no OCR or Whisper needed ----------

GEMINI_SCHEMA = {
    **SCHEMA,
    "properties": {"heard": {"type": "string"}, "seen": {"type": "string"}, **SCHEMA["properties"]},
    "required": ["heard", "seen"] + SCHEMA["required"],
}

GEMINI_INTRO = """You can WATCH and HEAR this reel. Before anything else fill:
- heard: a verbatim transcript of everything spoken (empty string if nobody speaks)
- seen: every piece of text shown on screen, verbatim, one line each, in order (empty string if none)
Everything you mark as FROM THE REEL must be backed by what you heard or saw.
In the instructions below, "the caption, transcript, on-screen text and frames" means the caption plus the video itself.

"""


def video_for_gemini(video: Path, out_dir: Path) -> bytes:
    """Reels are usually a few MB; shrink anything too big to send inline."""
    if video.stat().st_size <= GEMINI_MAX_MB * 1024 * 1024:
        return video.read_bytes()
    small = out_dir / "small.mp4"
    run(["ffmpeg", "-y", "-v", "error", "-i", str(video), "-vf", "scale=-2:480", "-r", "15",
         "-c:v", "libx264", "-crf", "32", "-preset", "veryfast", "-c:a", "aac", "-b:a", "64k", str(small)])
    return small.read_bytes()


def ask_gemini(video_bytes: bytes, caption: str, uploader: str, models: list[str] | None = None) -> tuple[dict, str]:
    prompt = GEMINI_INTRO + build_prompt(caption, uploader, "(you can hear it in the video)", "(you can see it in the video)")
    parts = [{"inline_data": {"mime_type": "video/mp4", "data": base64.b64encode(video_bytes).decode()}},
             {"text": prompt}]
    errors = []
    deadline = time.time() + GEMINI_BUDGET_S
    for model in models or GEMINI_MODELS:
        for use_schema, fast in ((True, True), (True, False), (False, False)):
            if time.time() >= deadline:
                raise RuntimeError(f"Gemini used its {GEMINI_BUDGET_S} s; handing over. Tried: {'; '.join(errors)[:200]}")
            # fast = low video resolution + little thinking (much quicker); dropped if the model refuses them
            config = {"temperature": 0, "responseMimeType": "application/json"}
            if use_schema:
                config["responseJsonSchema"] = GEMINI_SCHEMA
            if fast:
                config["mediaResolution"] = "MEDIA_RESOLUTION_LOW"
                config["thinkingConfig"] = {"thinkingLevel": "low"}
            body = {"contents": [{"parts": parts}], "generationConfig": config}
            for attempt in range(2):
                left = deadline - time.time()
                if left < 5:
                    raise RuntimeError(f"Gemini used its {GEMINI_BUDGET_S} s; handing over")
                try:
                    r = requests.post(GEMINI_URL.format(model=model), headers={"x-goog-api-key": GEMINI_API_KEY},
                                      json=body, timeout=min(GEMINI_TIMEOUT_S, left))
                except requests.Timeout:
                    raise RuntimeError(f"Gemini {model} took over {min(GEMINI_TIMEOUT_S, int(left))} s")
                if r.status_code != 429 or "limit: 0" in r.text:
                    break  # "limit: 0" = this model has no free quota on your key: don't wait, try the next
                if deadline - time.time() < 25:
                    break  # no time left to wait out a rate limit
                print(f"  gemini {model} rate limit, waiting 20 s")
                time.sleep(20)
            if r.status_code in (401, 403):
                global _gemini_blocked
                _gemini_blocked = r.text[:200]
                raise RuntimeError(f"Gemini refused the key ({r.status_code}), skipping Gemini until restart: {r.text[:160]}")
            if r.ok:
                data = r.json()
                texts = [p.get("text", "") for p in data["candidates"][0]["content"]["parts"] if not p.get("thought")]
                record = json.loads("".join(texts))
                for key in GEMINI_SCHEMA["required"]:   # plain JSON mode may skip fields
                    record.setdefault(key, [] if GEMINI_SCHEMA["properties"][key].get("type") == "array" else None)
                return record, model
            errors.append(f"{model}{'' if use_schema else ' (no schema)'}{' fast' if fast else ''}: "
                          f"{r.status_code} {r.text[:120]}")
            if r.status_code in (404, 429) or "not found" in r.text.lower():
                break  # this model is unavailable on your key: try the next one
    raise RuntimeError("Gemini failed: " + " | ".join(errors[-3:]))


def classify_gemini(video: Path, caption: str, uploader: str, model: str | None = None) -> dict:
    """Gemini watches the reel; the same code checks then run against what it heard and saw."""
    with tempfile.TemporaryDirectory() as tmp:
        data = video_for_gemini(video, Path(tmp))
    record, used = ask_gemini(data, caption, uploader, [model] if model else None)
    heard, seen = record.pop("heard", "") or "", record.pop("seen", "") or ""
    record["kind"] = record.get("kind") if record.get("kind") in KINDS else "other"
    text = f"{caption}\n{heard}\n{seen}"
    for check in (check_deadline, check_links, check_items, check_code, check_text_fields):
        record = check(record, text)
    record.update({"engine": f"gemini:{used}", "transcript": heard, "screen_text": seen})
    return record


def classify(caption: str, uploader: str, transcript: str, frames: list[str], model: str | None = None,
             screen: str = "") -> dict:
    """Model call plus every code check. Used by the worker and by eval.py.

    model=None picks automatically: Groq for text-only reels when a key is set, local otherwise
    (and local whenever Groq fails). "groq:<id>" forces Groq, any other name forces that Ollama model.
    """
    if model and model.startswith("groq:"):
        record, engine = ask_groq(caption, uploader, transcript, model[5:], screen), model
    elif model:
        record, engine = ask_local(caption, uploader, transcript, frames, model, screen), model
    else:
        record = None
        if CLOUD:  # no local model on the server: Groq reads the text, errors go to the retry queue
            record, engine = ask_groq(caption, uploader, transcript, screen=screen), f"groq:{GROQ_MODEL}"
        elif GROQ_API_KEY and not frames:
            try:
                record, engine = ask_groq(caption, uploader, transcript, screen=screen), f"groq:{GROQ_MODEL}"
            except Exception as exc:
                print(f"  groq failed, using local: {exc}")
        if record is None:
            record, engine = ask_local(caption, uploader, transcript, frames, screen=screen), LOCAL_MODEL
    text = f"{caption}\n{transcript}\n{screen}"
    for check in (check_deadline, check_links, check_items, check_code, check_text_fields):
        record = check(record, text)
    record["engine"] = engine
    return record


def urgency(record: dict) -> str:
    if record.get("deadline"):
        days = (datetime.strptime(record["deadline"], "%Y-%m-%d").date() - date.today()).days
        if days < 0:
            return "expired"
        return "high" if days <= 3 else "medium" if days <= 14 else "low"
    if record["kind"] in ("hackathon_or_event", "internship_or_job"):
        return "medium"  # time-sensitive by nature, even without a stated date
    return "low"


def tg(method: str, payload: dict) -> dict | None:
    """Call the Telegram Bot API; returns the result or None when offline/failed."""
    try:
        r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                          json={"chat_id": current_chat(), **payload}, timeout=20)
        return r.json().get("result") if r.ok else None
    except requests.RequestException:
        return None


class Progress:
    """A live 'working on it' message: step checklist, progress bar, running timer.

    A background thread re-edits the message every few seconds (so the timer moves even during
    long single steps) and sends Telegram's 'typing...' indicator.
    """

    STEPS = ["Reading the text on screen", "Listening to the audio", "Writing your notes"]
    TICK_S = 4

    def __init__(self, who: str, steps: list[str] | None = None):
        self.STEPS = steps or self.STEPS
        self.who = who
        self.started = time.time()
        self.current = 0
        self.notes = [""] * len(self.STEPS)
        self.bar = ""
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.chat = current_chat()
        sent = tg("sendMessage", {"chat_id": self.chat, "text": self.render()})
        self.message_id = sent["message_id"] if sent else None
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def render(self) -> str:
        elapsed = int(time.time() - self.started)
        lines = [f"\u23f3 Working on the reel{self.who}  \u00b7  {elapsed // 60}:{elapsed % 60:02d}"]
        for i, name in enumerate(self.STEPS):
            if i < self.current:
                mark, extra = "\u2705", f" ({self.notes[i]})" if self.notes[i] else ""
            elif i == self.current:
                mark, extra = "\U0001f504", f"  {self.bar}" if self.bar else ""
            else:
                mark, extra = "\u25ab\ufe0f", ""
            lines.append(f"{mark} {i + 1}. {name}{extra}")
        return "\n".join(lines)

    def frame(self, done: int, total: int) -> None:
        filled = round(8 * done / max(total, 1))
        with self._lock:
            self.bar = "\u2593" * filled + "\u2591" * (8 - filled) + f" {done}/{total}"

    def step_done(self, note: str = "", next_bar: str = "") -> None:
        with self._lock:
            self.notes[self.current] = note
            self.current += 1
            self.bar = next_bar
        self._push()

    def _push(self) -> None:
        if self.message_id is not None:
            with self._lock:
                text = self.render()
            tg("editMessageText", {"chat_id": self.chat, "message_id": self.message_id, "text": text})

    def _loop(self) -> None:
        while not self._stop.wait(self.TICK_S):
            tg("sendChatAction", {"chat_id": self.chat, "action": "typing"})
            self._push()

    def stop(self) -> int | None:
        self._stop.set()
        self._thread.join(timeout=2)
        return self.message_id


def result_text(record: dict) -> str:
    icon = {"high": "[HIGH]", "medium": "[MED]", "low": "[LOW]", "expired": "[EXPIRED]"}[record["urgency"]]
    lines = [f"{icon} {record['topic']} | {record['kind'].replace('_', ' ')}"]
    lines.append(f"\U0001f4a1 {record.get('tldr') or record['summary']}")
    lines.append(f"Do: {record['action']} (~{record['effort_minutes']} min)")
    if record.get("deadline"):
        lines.append(f"Deadline: {record['deadline']}  (\"{record['deadline_source']}\")")
    if record.get("comment_ask"):
        lines.append(actions.comment_line(record["comment_ask"]))
    extras = []
    if record.get("lesson"):
        extras.append("lesson")
    if record.get("items"):
        n = len(record["items"])
        extras.append(f"{n} item{'s' if n != 1 else ''}")
    if record.get("steps"):
        n = len(record["steps"])
        extras.append(f"{n} step{'s' if n != 1 else ''}")
    if record.get("code"):
        extras.append("code")
    if (record.get("done_for_you") or {}).get("content"):
        extras.append("draft for you")
    if record.get("flashcards"):
        extras.append("quiz")
    if extras:
        lines.append("Inside: " + " \u00b7 ".join(extras))
    if record.get("planned_for"):
        lines.append(f"\U0001f4c5 Planned: {record['planned_for']}")
    elif record.get("plan_note"):
        lines.append(f"\U0001f4c5 {record['plan_note']}")
    model = str(record.get("model", ""))
    engine = "Gemini" if model.startswith("gemini") else "Groq" if model.startswith("groq") else "local"
    if record.get("processing_s"):
        lines.append(f"\u23f1 {record['processing_s']:.0f} s ({engine})")
    return "\n".join(lines)


def notify(record: dict, message_id: int | None = None) -> bool:
    """Turn the progress message into the result (or send a new one)."""
    rows = []
    if any(record.get(k) for k in ("lesson", "key_points", "items", "steps", "code", "for_you")):
        rows.append([{"text": "\U0001f4d6 Full notes", "callback_data": f"notes:{record['id']}"}])
    if record.get("comment_ask") and str(record.get("url", "")).startswith("http"):
        rows.append([{"text": "\U0001f4ac Open reel to comment", "url": record["url"]}])
    if record.get("kind") not in planner.NOT_PLANNED_KINDS:
        rows.append([
            {"text": "\u2705 Done", "callback_data": f"done:{record['id']}"},
            {"text": "\u23ed Later", "callback_data": f"later:{record['id']}"},
            {"text": "\U0001f5d1 Skip", "callback_data": f"skip:{record['id']}"},
        ])
    rows.append([
        {"text": "\U0001f44d Right kind", "callback_data": f"ok:{record['id']}"},
        {"text": "\U0001f44e Wrong kind", "callback_data": f"bad:{record['id']}"},
    ])
    buttons = {"inline_keyboard": rows}
    payload = {"text": result_text(record), "reply_markup": buttons}
    if message_id is not None and tg("editMessageText", {"message_id": message_id, **payload}):
        return True
    return tg("sendMessage", payload) is not None


def finish_guest(record: dict, entry: dict, msg: int | None) -> None:
    """A guest's reel: saved in their own folder, card in their chat, no plan, no owner buttons."""
    record["guest"] = entry["guest"]
    record.pop("planned_for", None)
    path = guests.result_path(entry["guest"], entry["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [[{"text": "\U0001f4d6 Full notes", "callback_data": f"gn:{entry['id']}"}]]
    if record.get("comment_ask") and str(record.get("url", "")).startswith("http"):
        rows.append([{"text": "\U0001f4ac Open reel to comment", "url": record["url"]}])
    text = result_text(record)
    if record.get("comment_ask"):   # guests can't send resources back, so don't ask them to
        text = text.replace(", then paste or send me what they DM you (PDF, GitHub or any link)", "")
        text = text.replace(", then paste or send me what they reply (PDF, GitHub or any link)", "")
    payload = {"text": text, "reply_markup": {"inline_keyboard": rows}}
    sent = (msg is not None and tg("editMessageText", {"message_id": msg, **payload})) or tg("sendMessage", payload)
    record["notified"] = bool(sent)
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    if not KEEP_VIDEOS:
        Path(entry["file"]).unlink(missing_ok=True)
    print(f"[done] {entry['id']} (guest {entry['guest']})  {record['kind']}  {record['processing_s']} s")


def pending() -> list[dict]:
    if not INBOX.exists():
        return []
    items, seen = [], set()
    for line in INBOX.read_text(encoding="utf-8").split("\n"):  # not splitlines(): captions can hold \u2028
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue  # line still being written by the bot
        rid = entry.get("id")
        key = (entry.get("guest"), rid)
        if entry.get("status") == "downloaded" and rid and key not in seen:
            seen.add(key)
            done = (guests.result_path(entry["guest"], rid) if entry.get("guest") else RESULTS / f"{rid}.json")
            if not done.exists():
                items.append(entry)
    return items


def process(entry: dict) -> None:
    rid = entry["id"]
    video = Path(entry["file"])
    info_path = video.with_suffix(".info.json")
    info = json.loads(info_path.read_text(encoding="utf-8")) if info_path.exists() else {}
    caption = info.get("description") or entry.get("caption") or ""
    uploader = info.get("uploader") or entry.get("uploader") or ""

    started = time.time()
    who = f" from {uploader}" if uploader else ""

    if GEMINI_API_KEY and not _gemini_blocked and (PRIMARY == "gemini" or not GROQ_API_KEY):
        gbar = Progress(who, ["Sending the video to Gemini", "Gemini is watching and writing your notes"])
        try:
            gbar.step_done(f"{video.stat().st_size / 1e6:.1f} MB", next_bar="usually 10-30 s")
            record = classify_gemini(video, caption, uploader)
            msg = gbar.stop()
            seconds = duration_of(video)
            print(f"  gemini {time.time() - started:.0f}s ({record['engine']})")
            finish(record, entry, caption, uploader, seconds, started, msg, heard_by="gemini", frames_used=0)
            return
        except Exception as exc:
            print(f"  gemini failed, using backup: {str(exc)[:200]}")
            old = gbar.stop()
            if old is not None:
                tg("editMessageText", {"message_id": old,
                                       "text": "\u21aa\ufe0f Gemini couldn't take this one, switching to the backup engine..."})

    bar = Progress(who)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            seconds = duration_of(video)
            frames = [] if CLOUD else extract_frames(video, seconds, tmp)
            t_media = time.time()
            screen = screen_text(video, seconds, tmp, on_frame=bar.frame)
            t_ocr = time.time()
            bar.step_done(f"{len(screen.split())} words, {t_ocr - t_media:.0f} s",
                          next_bar="via Groq" if GROQ_API_KEY else "on this computer")
            transcript, heard_by = transcribe(video, tmp)
            t_whisper = time.time()
            if len(transcript.split()) >= TALKING_WORDS or len(screen.split()) >= SCREEN_WORDS:
                frames = []   # enough text: images misled the 4B model, text carries it
        brain = "via Groq" if (GROQ_API_KEY and not frames) else "local model, ~1 min"
        bar.step_done(f"{len(transcript.split())} words, {t_whisper - t_ocr:.0f} s", next_bar=brain)
        record = classify(caption, uploader, transcript, frames, screen=screen)
        t_llm = time.time()
    except Exception as exc:
        failed = bar.stop()
        if failed is not None:
            tg("editMessageText", {"message_id": failed,
                                   "text": f"\u26a0\ufe0f Couldn't finish this reel yet: {str(exc)[:150]}\nRetrying shortly."})
        raise
    msg = bar.stop()
    print(f"  media {t_media - started:.0f}s | ocr {t_ocr - t_media:.0f}s | whisper {t_whisper - t_ocr:.0f}s "
          f"({heard_by}) | llm {t_llm - t_whisper:.0f}s ({record['engine']})")
    record.update({"transcript": transcript, "screen_text": screen})
    finish(record, entry, caption, uploader, seconds, started, msg, heard_by=heard_by, frames_used=len(frames))


def finish(record: dict, entry: dict, caption: str, uploader: str, seconds: float, started: float,
           msg: int | None, heard_by: str, frames_used: int) -> None:
    rid = entry["id"]
    record.update({
        "id": rid, "url": entry["url"], "uploader": uploader, "duration_s": round(seconds, 1),
        "caption": caption, "model": record["engine"], "transcribed_by": heard_by,
        "frames_used": frames_used,
        "processed_at": datetime.now().isoformat(timespec="seconds"),
        "processing_s": round(time.time() - started, 1),
    })
    record["urgency"] = urgency(record)
    ask = actions.comment_ask(record)
    if ask:
        record["comment_ask"] = ask
        if (record.get("action") or "").lower().startswith(("none", "no action", "watch")) or not record.get("action"):
            record["action"] = (f'DM "{ask["keyword"]}" to the creator, then send me what they DM you'
                                if ask["mode"] == "dm"
                                else f'Comment "{ask["keyword"]}" on the reel, then send me what they DM you')
    if entry.get("guest"):
        finish_guest(record, entry, msg)
        return
    path = RESULTS / f"{rid}.json"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        slot = planner.slot_of(rid)
        if slot:
            record["planned_for"] = f"{planner.when(slot['start'])} ({slot['minutes']} min)"
        elif record.get("kind") not in planner.NOT_PLANNED_KINDS and record["urgency"] != "expired":
            missed = next((u for u in planner.plan()["unplanned"] if u["id"] == rid), None)
            if missed:
                record["plan_note"] = f"Not planned: {missed['reason']}. Add time with /slots"
    except Exception as exc:  # planning must never block the result
        print(f"  planning failed: {exc}")
    record["notified"] = notify(record, msg)
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    if not KEEP_VIDEOS:  # the server's disk is small; the notes keep everything that matters
        try:
            Path(entry["file"]).unlink(missing_ok=True)
        except OSError:
            pass
    print(f"[done] {rid}  {record['kind']}  {record['urgency']}  {record['processing_s']} s")


def resend_unnotified() -> None:
    for path in RESULTS.glob("*.json"):
        record = json.loads(path.read_text(encoding="utf-8"))
        if not record.get("notified") and notify(record):
            record["notified"] = True
            path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")


def item_buttons(assignments: list[dict]) -> dict:
    rows = []
    for i, a in enumerate(assignments, 1):
        rows.append([{"text": f"\U0001f4d6 {i}. {a['title']}"[:40], "callback_data": f"notes:{a['id']}"},
                     {"text": "\u2705", "callback_data": f"done:{a['id']}"},
                     {"text": "\u23ed", "callback_data": f"later:{a['id']}"}])
    return {"inline_keyboard": rows}


def send_reminders() -> None:
    """Called every loop: a message when a slot starts, and a morning plan once a day."""
    now = datetime.now()
    slots, _ = planner.load_slots()
    done = planner.load_reminded()
    current = planner.window_now(slots, now)
    if current:
        key = f"slot:{current[1].isoformat(timespec='minutes')}"
        if key not in done:
            items = [a for a in planner.plan(now)["assignments"] if current[0] <= a["start"] < current[1]]
            if items:
                total = sum(a["minutes"] for a in items)
                lines = [f"\u23f0 Your slot is now, until {planner.when(current[1], now).split(' ', 1)[1]} "
                         f"({total} min planned):"]
                lines += [f"{i}. {a['title']} ({a['minutes']} min)" for i, a in enumerate(items, 1)]
                lines.append("\nTap a title for its notes, \u2705 when done, \u23ed to move it to your next slot.")
                if tg("sendMessage", {"text": "\n".join(lines), "reply_markup": item_buttons(items)}):
                    planner.mark_reminded(key)
            else:
                planner.mark_reminded(key)  # nothing planned: stay quiet
    digest_key = f"digest:{now.date().isoformat()}"
    if now.strftime("%H:%M") >= DIGEST_TIME and now.hour < 12 and digest_key not in done:
        p = planner.plan(now)
        today = [a for a in p["assignments"] if a["start"].date() == now.date()]
        soon = [a for a in p["assignments"] if a.get("deadline") and a["start"].date() > now.date()][:3]
        lines = ["\u2600\ufe0f Today's plan"]
        lines += [f"\u2022 {planner.when(a['start'], now).split(' ', 1)[1]}: {a['title']} ({a['minutes']} min)"
                  for a in today] or ["\u2022 Nothing planned today. Enjoy the free time."]
        going = [r for r in events.open_events() if r.get("radar") == "interested"
                 and (r.get("starts") or "")[:10] == now.date().isoformat()]
        if going:
            lines += ["", "\U0001f5d3 Events you starred today:"] + [
                f"\u2022 {datetime.fromisoformat(r['starts']):%I:%M %p}: {r['topic']} ({events.where_of(r)})"
                .replace("\u2022 0", "\u2022 ") for r in going]
        if soon:
            lines += ["", "Deadlines coming up:"] + [f"\u2022 {a['title']}: due {a['deadline']}" for a in soon]
        if p["unplanned"]:
            lines += ["", f"\u26a0\ufe0f {len(p['unplanned'])} reel(s) don't fit your slots. See /week or add time with /slots."]
        payload = {"text": "\n".join(lines)}
        if today:
            payload["reply_markup"] = item_buttons(today)
        if tg("sendMessage", payload):
            planner.mark_reminded(digest_key)


def check_events(force: bool = False) -> None:
    """Once a day after EVENTS_TIME (or when the laptop wakes later), look for new hackathons."""
    if EVENTS_TIME == "0":
        return
    now = datetime.now()
    key = f"events:{now.date().isoformat()}"
    if not force and (now.strftime("%H:%M") < EVENTS_TIME or key in planner.load_reminded()):
        return
    planner.mark_reminded(key)  # one try per day, even if a site is down
    new, status = events.run()
    print(f"[events] {len(new)} new | " + " | ".join(f"{k} {v}" for k, v in status.items()))
    if new:
        text, rows = events.digest(new, f"\U0001f4e1 Events radar: {len(new)} new for you")
        text += "\n\n\u2b50 Plan = fit it into your slots before it closes. \u2716 = not interested. /events for all."
        tg("sendMessage", {"text": text, "reply_markup": {"inline_keyboard": rows},
                           "disable_web_page_preview": True})
    failed = [k for k, v in status.items() if v.startswith("failed")]
    if len(failed) == len(status):
        tg("sendMessage", {"text": "\u26a0\ufe0f Events radar couldn't reach any site today. Details: /events status"})


def weekend_message(head: str) -> tuple[str, dict] | None:
    sat, items = events.weekend_events()
    if not items:
        return None
    text, rows = events.digest(items[:12], f"{head} ({sat:%d %b} and {sat + timedelta(days=1):%d %b}): "
                                           f"{len(items)} event{'s' if len(items) != 1 else ''}", mark_match=True)
    text += ("\n\n\U0001f3af = matches your topics. \u2b50 Plan = RSVP reminder before it, "
             "and \U0001f4c5 under \U0001f4d6 adds it to your calendar.")
    return text[:4000], {"inline_keyboard": rows}


def check_last_call() -> None:
    """Starred events you haven't marked done: one nudge the evening before they close, one on the day.
    These come even outside your free-time slots, so a busy or sleepy evening doesn't cost you a deadline."""
    now = datetime.now()
    today = now.date()
    done_tasks = planner.load_tasks()
    sent = planner.load_reminded()
    for r in events.open_events():
        if r.get("radar") != "interested" or done_tasks.get(r["id"], {}).get("status") == "done":
            continue
        due = date.fromisoformat(r["deadline"])
        if r.get("starts"):   # a meetup: 3 hours before it starts
            start = datetime.fromisoformat(r["starts"])
            nudges = [("lastcall:meet", start - timedelta(hours=3) <= now < start,
                       f"\u23f0 Starts at {start:%I:%M %p}".replace(" 0", " ") + " today")]
        else:
            nudges = [("lastcall:eve", due == today + timedelta(days=1) and now.strftime("%H:%M") >= "20:00",
                       "\u23f0 Closes tomorrow"),
                      ("lastcall:day", due == today and now.strftime("%H:%M") >= "09:00",
                       "\U0001f6a8 Closes today")]
        for tag, due_now, head in nudges:
            key = f"{tag}:{r['id']}"
            if not due_now or key in sent:
                continue
            text = (f"{head}: {r.get('topic', '')}\n{events.where_of(r)}\n\n"
                    "Not marked registered yet. Your kit is ready, so it's about 2 minutes. "
                    "Tap \u2705 when you're in, and I'll stop reminding you.")
            buttons = {"inline_keyboard": [
                [{"text": "\U0001f517 Open event page", "url": r["url"]}],
                [{"text": "\U0001f4dd Registration kit", "callback_data": f"kit:{r['id']}"},
                 {"text": "\u2705 Registered", "callback_data": f"done:{r['id']}"}]]}
            if tg("sendMessage", {"text": text, "reply_markup": buttons, "disable_web_page_preview": True}):
                planner.mark_reminded(key)


def check_weekend() -> None:
    """Friday evening: what's on near you this Saturday and Sunday."""
    if WEEKEND_TIME == "0":
        return
    day, _, at = WEEKEND_TIME.partition(" ")
    days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    now = datetime.now()
    key = f"weekend:{now.date().isoformat()}"
    if days[now.weekday()] != day[:3].lower() or now.strftime("%H:%M") < (at or "18:00") \
            or key in planner.load_reminded():
        return
    planner.mark_reminded(key)
    events.run()  # fresh list first
    msg = weekend_message("\U0001f5d3 This weekend near you")
    if msg:
        tg("sendMessage", {"text": msg[0], "reply_markup": msg[1], "disable_web_page_preview": True})


MAX_TRIES = 3
_failures: dict[str, int] = {}


def main() -> None:
    gemini_first = GEMINI_API_KEY and (PRIMARY == "gemini" or not GROQ_API_KEY)
    online = (f"Gemini {GEMINI_MODELS[0]} first, Groq {GROQ_MODEL} as backup, " if gemini_first and GROQ_API_KEY
              else f"Gemini {GEMINI_MODELS[0]} first, " if gemini_first
              else f"Groq {GROQ_MODEL} first, " if GROQ_API_KEY else "")
    if CLOUD:
        print(f"Worker running (cloud): {online}no local models. Ctrl+C to stop.")
    else:
        print(f"Worker running: {online}local {LOCAL_MODEL} + whisper-{WHISPER_SIZE} otherwise. Ctrl+C to stop.")
    threading.Thread(target=housekeeping, daemon=True, name="housekeeping").start()
    waiting_before: list[str] = []
    while True:
        queue = [e for e in pending() if _failures.get(e["id"], 0) < MAX_TRIES]
        queue.sort(key=lambda e: bool(e.get("guest")))   # the owner's reels first (stable: oldest first within each)
        ids = [e["id"] for e in queue]
        if ids and ids != waiting_before:
            print(f"[queue] {len(ids)} waiting: {', '.join(ids[:5])}")
        waiting_before = ids
        for entry in queue:
            rid = entry["id"]
            _ctx.chat = entry.get("chat_id") or OWNER_ID
            _ctx.guest = entry.get("guest")
            print(f"[start] {rid}" + (f" (guest {_ctx.guest})" if _ctx.guest else ""))
            try:
                process(entry)
            except Exception as exc:
                _failures[rid] = _failures.get(rid, 0) + 1
                print(f"[error] {rid}: {exc} (try {_failures[rid]}/{MAX_TRIES})")
                if _failures[rid] == MAX_TRIES:
                    tg("sendMessage", {"text": f"\u26a0\ufe0f Couldn't process {rid} after {MAX_TRIES} tries: "
                                               f"{str(exc)[:200]}\nIt will be retried after a restart."})
            finally:
                _ctx.chat, _ctx.guest = OWNER_ID, None
            if entry.get("guest"):
                break   # one guest reel at a time, then look again so a new reel from the owner jumps ahead
        time.sleep(5)   # reels never wait behind reminders or the events radar


def check_study() -> None:
    """Each study plan's daily set, sent at the start of your free time on its days."""
    now = datetime.now()
    today = now.date().isoformat()
    for plan in study.all_plans():
        if today in plan.get("sent", {}) or not study.study_day(plan, now.date()):
            continue
        if now.strftime("%H:%M") < study.send_time(now.date()):
            continue
        done, total = study.progress(plan)
        if done == total:
            if not plan.get("finished_note"):
                tg("sendMessage", {"text": f"\U0001f3c1 You finished {plan['title']}: {total}/{total}. "
                                           "That's the whole list. Delete or keep it in /study."})
                plan["finished_note"] = True
                study.save(plan, study.PLANS)
            continue
        items = study.today_items(plan)
        plan.setdefault("sent", {})[today] = [i["n"] for i in items]
        if not items:   # slow pace: not a study day for this plan
            study.save(plan, study.PLANS)
            continue
        plan["quiet_days"] = plan.get("quiet_days", 0) + 1   # any tap resets this to 0
        text, rows = study.day_message(plan, items)
        if plan["quiet_days"] > 3:
            text += "\n\nNo taps for a few days. Want to slow it down?"
            rows.append([{"text": "\U0001f40c Half the pace", "callback_data": f"sd:slow:{plan['id']}"},
                         {"text": "\u23f8 Pause", "callback_data": f"sd:pause:{plan['id']}"},
                         {"text": "\U0001f4aa Keep going", "callback_data": f"sd:keep:{plan['id']}"}])
        if tg("sendMessage", {"text": text, "reply_markup": {"inline_keyboard": rows},
                              "disable_web_page_preview": True}):
            study.save(plan, study.PLANS)


def housekeeping() -> None:
    """Reminders, events radar, deadline nudges and resending missed cards, on their own thread,
    so a slow website or Telegram hiccup can never hold up a reel. Slow steps are logged."""
    import traceback
    tasks = [("resend", resend_unnotified), ("reminders", send_reminders), ("events", check_events),
             ("weekend", check_weekend), ("last call", check_last_call), ("study", check_study)]
    while True:
        for name, task in tasks:
            started = time.time()
            try:
                task()
            except Exception:
                print(f"[{name}] failed:\n{traceback.format_exc(limit=3)}")
            took = time.time() - started
            if took > 20:
                print(f"[{name}] took {took:.0f} s")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
