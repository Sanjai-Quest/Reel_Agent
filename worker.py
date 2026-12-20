"""
Reel worker: picks up reels the bot downloaded, works out what each one is,
and messages you the result on Telegram with Right / Wrong buttons.

For every new reel in data/inbox.jsonl:
  1. ffprobe/ffmpeg  -> duration, 16 kHz audio, 3 frames
  2. faster-whisper  -> transcript
  3. talking reel (40+ words): text only; quiet reel: transcript + 3 frames
  4. online + GROQ_API_KEY: Groq (whisper-large-v3-turbo + gpt-oss-120b), seconds per reel
     offline, no key, a quiet reel that needs frames, or any Groq error: local Ollama qwen3.5:4b
  5. code checks: deadline must be quoted from the reel, no invented links/domains
  6. urgency scored in code, saved to data/results/<id>.json, sent to Telegram

Run:  python worker.py   (or let run_all.py start it)
"""
import base64
import json
import os
import re
import subprocess
import tempfile
import time
import wave
from datetime import date, datetime
from pathlib import Path

import numpy as np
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
TALKING_WORDS = 40          # at or above this many spoken words, skip images
POLL_SECONDS = 20

DATA = Path("data")
INBOX = DATA / "inbox.jsonl"
RESULTS = DATA / "results"
RESULTS.mkdir(parents=True, exist_ok=True)

KINDS = [
    "hackathon_or_event", "internship_or_job", "coding_tutorial", "concept_explainer",
    "tool_or_repo", "course_or_resource", "place", "recipe", "fitness", "entertainment", "other",
]

# field order matters: the model writes summary and topic before it picks a kind
SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "topic": {"type": "string"},
        "kind": {"type": "string", "enum": KINDS},
        "action": {"type": "string"},
        "deadline": {"type": ["string", "null"]},
        "deadline_source": {"type": ["string", "null"]},
        "effort_minutes": {"type": "integer"},
        "links_mentioned": {"type": "array", "items": {"type": "string"}},
        "tags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "topic", "kind", "action", "deadline", "deadline_source",
                 "effort_minutes", "links_mentioned", "tags"],
    "additionalProperties": False,
}

PROMPT = """You sort saved Instagram reels for one student (AI & Data Science, final year).
Use ONLY the caption, transcript and frames below. Never add facts from your own knowledge.
Never write a URL or domain that is not written in the caption or transcript, in any field.

Fill every field:
- summary: at most 2 short sentences, what the reel actually says or shows.
- topic: 2-6 words.
- kind: one of the allowed values. Decide it from what the caption and transcript are about; frames only add detail.
- action: one concrete thing the student could do with it (e.g. "Register before the deadline", "Try the code in a notebook").
  Never suggest commenting, liking, following or DMing the creator. If the reel only gives the resource "on comment", suggest searching for the named items instead.
- deadline: YYYY-MM-DD only if an explicit date appears in the caption, transcript or frames, else null. Today is {today}.
- deadline_source: copy the exact words that state the deadline, else null.
- effort_minutes: honest estimate to act on it.
- links_mentioned: URLs, repo or site names copied exactly as written in the caption or transcript. Never add .com or guess a URL. Empty list if none.
- tags: 2-5 lowercase tags.

CAPTION (by {uploader}):
{caption}

TRANSCRIPT:
{transcript}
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
            print(f"  groq whisper failed, using local: {exc}")
    return transcribe_local(wav), "local"


def build_prompt(caption: str, uploader: str, transcript: str) -> str:
    return PROMPT.format(today=date.today().isoformat(), uploader=uploader or "unknown",
                         caption=caption[:2000] or "(none)", transcript=transcript[:6000] or "(no speech)")


def ask_groq(caption: str, uploader: str, transcript: str, model: str = GROQ_MODEL) -> dict:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": build_prompt(caption, uploader, transcript)}],
        "temperature": 0,
        "reasoning_effort": "low",
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "reel", "strict": True, "schema": SCHEMA}},
    }
    r = requests.post(f"{GROQ_URL}/chat/completions", headers=groq_headers(), json=body, timeout=90)
    if not r.ok:
        raise RuntimeError(f"Groq {r.status_code}: {r.text[:200]}")
    return json.loads(r.json()["choices"][0]["message"]["content"])


def ask_local(caption: str, uploader: str, transcript: str, frames: list[str], model: str = LOCAL_MODEL) -> dict:
    prompt = build_prompt(caption, uploader, transcript)
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt, "images": frames}],
        "format": SCHEMA,
        "think": False,          # routine extraction: no long reasoning on a laptop CPU
        "stream": False,
        "keep_alive": "5m",
        "options": {"temperature": 0, "num_ctx": 8192, "num_thread": 6},
    }
    r = requests.post(f"{OLLAMA_URL}/api/chat", json=body, timeout=600)
    r.raise_for_status()
    return json.loads(r.json()["message"]["content"])


def check_deadline(record: dict, caption: str, transcript: str) -> dict:
    """Keep a deadline only if its quoted source really appears in the reel's text."""
    source = (record.get("deadline_source") or "").strip().lower()
    text = f"{caption}\n{transcript}".lower()
    valid_date = True
    try:
        datetime.strptime(record.get("deadline") or "", "%Y-%m-%d")
    except ValueError:
        valid_date = False
    if not (source and source in text and valid_date):
        record["deadline"], record["deadline_source"] = None, None
    return record


def check_links(record: dict, caption: str, transcript: str) -> dict:
    """Keep only names/URLs that really appear in the reel's text (no guessed domains)."""
    text = f"{caption}\n{transcript}".lower()
    record["links_mentioned"] = [x for x in record.get("links_mentioned", []) if x.strip().lower() in text]
    return record


def check_text_fields(record: dict, caption: str, transcript: str) -> dict:
    """Remove domains the model invented in summary/action (not written in the reel)."""
    text = f"{caption}\n{transcript}".lower()
    for field in ("summary", "action"):
        bad = [d for d in DOMAIN.findall(record.get(field) or "") if d.lower() not in text]
        if not bad:
            continue
        if field == "action":
            names = ", ".join(record.get("links_mentioned") or [])
            suffix = (": " + names) if names else ""
            record["action"] = "Look up the sites named in the reel" + suffix + " before signing up."
        else:
            for d in bad:
                record[field] = record[field].replace(d, "[unverified link]")
    return record


def classify(caption: str, uploader: str, transcript: str, frames: list[str], model: str | None = None) -> dict:
    """Model call plus every code check. Used by the worker and by eval.py.

    model=None picks automatically: Groq for text-only reels when a key is set, local otherwise
    (and local whenever Groq fails). "groq:<id>" forces Groq, any other name forces that Ollama model.
    """
    if model and model.startswith("groq:"):
        record, engine = ask_groq(caption, uploader, transcript, model[5:]), model
    elif model:
        record, engine = ask_local(caption, uploader, transcript, frames, model), model
    else:
        record = None
        if GROQ_API_KEY and not frames:
            try:
                record, engine = ask_groq(caption, uploader, transcript), f"groq:{GROQ_MODEL}"
            except Exception as exc:
                print(f"  groq failed, using local: {exc}")
        if record is None:
            record, engine = ask_local(caption, uploader, transcript, frames), LOCAL_MODEL
    record = check_deadline(record, caption, transcript)
    record = check_links(record, caption, transcript)
    record = check_text_fields(record, caption, transcript)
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
                          json={"chat_id": OWNER_ID, **payload}, timeout=20)
        return r.json().get("result") if r.ok else None
    except requests.RequestException:
        return None


def progress(message_id: int | None, text: str) -> int | None:
    """Show/update a 'working on it' message; returns its id so later steps can edit it."""
    if message_id is None:
        sent = tg("sendMessage", {"text": text})
        return sent["message_id"] if sent else None
    tg("editMessageText", {"message_id": message_id, "text": text})
    return message_id


def result_text(record: dict) -> str:
    icon = {"high": "[HIGH]", "medium": "[MED]", "low": "[LOW]", "expired": "[EXPIRED]"}[record["urgency"]]
    lines = [
        f"{icon} {record['topic']} | {record['kind'].replace('_', ' ')}",
        record["summary"],
        f"Do: {record['action']} (~{record['effort_minutes']} min)",
    ]
    if record.get("deadline"):
        lines.append(f"Deadline: {record['deadline']}  (\"{record['deadline_source']}\")")
    engine = "Groq" if str(record.get("model", "")).startswith("groq") else "local"
    if record.get("processing_s"):
        lines.append(f"\u23f1 {record['processing_s']:.0f} s ({engine})")
    return "\n".join(lines)


def notify(record: dict, message_id: int | None = None) -> bool:
    """Turn the progress message into the result (or send a new one)."""
    buttons = {"inline_keyboard": [[
        {"text": "\u2705 Right", "callback_data": f"ok:{record['id']}"},
        {"text": "\u274c Wrong kind", "callback_data": f"bad:{record['id']}"},
    ]]}
    payload = {"text": result_text(record), "reply_markup": buttons}
    if message_id is not None and tg("editMessageText", {"message_id": message_id, **payload}):
        return True
    return tg("sendMessage", payload) is not None


def pending() -> list[dict]:
    if not INBOX.exists():
        return []
    items, seen = [], set()
    for line in INBOX.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue  # line still being written by the bot
        rid = entry.get("id")
        if entry.get("status") == "downloaded" and rid and rid not in seen:
            seen.add(rid)
            if not (RESULTS / f"{rid}.json").exists():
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
    msg = progress(None, f"\u23f3 Working on the reel{who}...\nStep 1/2: listening to the audio")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        seconds = duration_of(video)
        frames = extract_frames(video, seconds, tmp)
        t_media = time.time()
        transcript, heard_by = transcribe(video, tmp)
        t_whisper = time.time()
        if len(transcript.split()) >= TALKING_WORDS:
            frames = []   # talking reel: images misled the 4B model, the transcript carries it
    brain = "Groq" if (GROQ_API_KEY and not frames) else "the local model (can take ~1 min)"
    msg = progress(msg, f"\u23f3 Working on the reel{who}...\n"
                        f"Step 1/2: audio done ({t_whisper - t_media:.0f} s)\n"
                        f"Step 2/2: understanding it with {brain}")
    record = classify(caption, uploader, transcript, frames)
    t_llm = time.time()
    print(f"  media {t_media - started:.0f}s | whisper {t_whisper - t_media:.0f}s ({heard_by}) | "
          f"llm {t_llm - t_whisper:.0f}s ({record['engine']})")
    record.update({
        "id": rid, "url": entry["url"], "uploader": uploader, "duration_s": round(seconds, 1),
        "transcript": transcript, "caption": caption, "model": record["engine"], "transcribed_by": heard_by,
        "frames_used": len(frames),
        "processed_at": datetime.now().isoformat(timespec="seconds"),
        "processing_s": round(time.time() - started, 1),
    })
    record["urgency"] = urgency(record)
    record["notified"] = notify(record, msg)
    (RESULTS / f"{rid}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[done] {rid}  {record['kind']}  {record['urgency']}  {record['processing_s']} s")


def resend_unnotified() -> None:
    for path in RESULTS.glob("*.json"):
        record = json.loads(path.read_text(encoding="utf-8"))
        if not record.get("notified") and notify(record):
            record["notified"] = True
            path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")


MAX_TRIES = 3
_failures: dict[str, int] = {}


def main() -> None:
    online = f"Groq {GROQ_MODEL} when online, " if GROQ_API_KEY else "no GROQ_API_KEY (local only), "
    print(f"Worker running: {online}local {LOCAL_MODEL} + whisper-{WHISPER_SIZE} otherwise. Ctrl+C to stop.")
    while True:
        for entry in pending():
            rid = entry["id"]
            if _failures.get(rid, 0) >= MAX_TRIES:
                continue  # gave up on this one until the worker restarts
            print(f"[start] {rid}")
            try:
                process(entry)
            except Exception as exc:
                _failures[rid] = _failures.get(rid, 0) + 1
                print(f"[error] {rid}: {exc} (try {_failures[rid]}/{MAX_TRIES})")
                if _failures[rid] == MAX_TRIES:
                    tg("sendMessage", {"text": f"\u26a0\ufe0f Couldn't process {rid} after {MAX_TRIES} tries: "
                                               f"{str(exc)[:200]}\nIt will be retried after a restart."})
        resend_unnotified()
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
