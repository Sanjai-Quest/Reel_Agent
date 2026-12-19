"""
Reel worker: picks up reels the bot downloaded, works out what each one is,
and messages you the result on Telegram.

For every new reel in data/inbox.jsonl:
  1. ffprobe/ffmpeg  -> duration, 16 kHz audio, 3 frames
  2. faster-whisper  -> transcript
  3. Ollama (qwen3.5:4b, local) -> JSON record: kind, topic, summary, action, deadline...
  4. checks the deadline is really in the caption/transcript (drops it if not)
  5. scores urgency in code, saves data/results/<id>.json, sends you a Telegram message

Setup (inside the venv):
  pip install faster-whisper requests python-dotenv
  ffmpeg on PATH, Ollama running, and:  ollama pull qwen3.5:4b
Run (second terminal, bot keeps running in the first):
  python worker.py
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
POLL_SECONDS = 20

DATA = Path("data")
INBOX = DATA / "inbox.jsonl"
RESULTS = DATA / "results"
RESULTS.mkdir(parents=True, exist_ok=True)

KINDS = [
    "hackathon_or_event", "internship_or_job", "coding_tutorial", "concept_explainer",
    "tool_or_repo", "course_or_resource", "place", "recipe", "fitness", "entertainment", "other",
]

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
}

PROMPT = """You sort saved Instagram reels for one student (AI & Data Science, final year).
Use ONLY the caption, transcript and frames below. Never add facts from your own knowledge.
Never write a URL or domain that is not written in the caption or transcript, in any field.

Fill every field:
- kind: one of the allowed values. Decide it from what the caption and transcript are about; frames only add detail.
- topic: 2-6 words.
- summary: at most 2 short sentences, what the reel actually says or shows.
- action: one concrete thing the student could do with it (e.g. "Register before the deadline", "Try the code in a notebook").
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

_whisper = None


def run(cmd: list[str]) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.strip()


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


def transcribe(video: Path, out_dir: Path) -> str:
    global _whisper
    wav = out_dir / "audio.wav"
    try:
        run(["ffmpeg", "-y", "-v", "error", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000", str(wav)])
    except subprocess.CalledProcessError:
        return ""  # reel has no audio track
    if _whisper is None:
        from faster_whisper import WhisperModel
        _whisper = WhisperModel(WHISPER_SIZE, device=WHISPER_DEVICE, compute_type="int8")
    with wave.open(str(wav), "rb") as w:
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    segments, _ = _whisper.transcribe(audio, vad_filter=True)
    return " ".join(s.text.strip() for s in segments)


def ask_local_model(caption: str, uploader: str, transcript: str, frames: list[str]) -> dict:
    prompt = PROMPT.format(today=date.today().isoformat(), uploader=uploader or "unknown",
                           caption=caption[:2000] or "(none)", transcript=transcript[:6000] or "(no speech)")
    body = {
        "model": LOCAL_MODEL, "frames_used": len(frames),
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


DOMAIN = re.compile(r"\b[\w-]+(?:\.[\w-]+)*\.(?:com|ai|io|net|org|dev|app|co|in|gg|xyz|me)\b", re.I)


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


def urgency(record: dict) -> str:
    if record.get("deadline"):
        days = (datetime.strptime(record["deadline"], "%Y-%m-%d").date() - date.today()).days
        if days < 0:
            return "expired"
        return "high" if days <= 3 else "medium" if days <= 14 else "low"
    if record["kind"] in ("hackathon_or_event", "internship_or_job"):
        return "medium"  # time-sensitive by nature, even without a stated date
    return "low"


def notify(record: dict) -> bool:
    icon = {"high": "[HIGH]", "medium": "[MED]", "low": "[LOW]", "expired": "[EXPIRED]"}[record["urgency"]]
    lines = [
        f"{icon} {record['topic']} | {record['kind'].replace('_', ' ')}",
        record["summary"],
        f"Do: {record['action']} (~{record['effort_minutes']} min)",
    ]
    if record.get("deadline"):
        lines.append(f"Deadline: {record['deadline']}  (\"{record['deadline_source']}\")")
    try:
        r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                          json={"chat_id": OWNER_ID, "text": "\n".join(lines)}, timeout=20)
        return r.ok
    except requests.RequestException:
        return False  # offline: try again on the next loop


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
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        seconds = duration_of(video)
        frames = extract_frames(video, seconds, tmp)
        t_media = time.time()
        transcript = transcribe(video, tmp)
        t_whisper = time.time()
        if len(transcript.split()) >= 40:   # talking reel: skip images
            frames = []   # talking reel: the transcript carries it
    record = ask_local_model(caption, uploader, transcript, frames)
    t_llm = time.time()
    print(f"  media {t_media - started:.0f}s | whisper {t_whisper - t_media:.0f}s | llm {t_llm - t_whisper:.0f}s")
    record = check_deadline(record, caption, transcript)
    record = check_links(record, caption, transcript)
    record = check_text_fields(record, caption, transcript)
    record.update({
        "id": rid, "url": entry["url"], "uploader": uploader, "duration_s": round(seconds, 1),
        "transcript": transcript, "caption": caption, "model": LOCAL_MODEL, "frames_used": len(frames),
        "processed_at": datetime.now().isoformat(timespec="seconds"),
        "processing_s": round(time.time() - started, 1),
    })
    record["urgency"] = urgency(record)
    record["notified"] = notify(record)
    (RESULTS / f"{rid}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[done] {rid}  {record['kind']}  {record['urgency']}  {record['processing_s']} s")


def resend_unnotified() -> None:
    for path in RESULTS.glob("*.json"):
        record = json.loads(path.read_text(encoding="utf-8"))
        if not record.get("notified") and notify(record):
            record["notified"] = True
            path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> None:
    print(f"Worker running with {LOCAL_MODEL} and whisper-{WHISPER_SIZE} on {WHISPER_DEVICE}. Ctrl+C to stop.")
    while True:
        for entry in pending():
            print(f"[start] {entry['id']}")
            try:
                process(entry)
            except Exception as exc:
                print(f"[error] {entry['id']}: {exc}")
        resend_unnotified()
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()