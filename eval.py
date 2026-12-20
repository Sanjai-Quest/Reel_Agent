"""
Regression test: re-runs every reel you rated in Telegram through the current
prompt + model and checks the kind against your label.

Run it after ANY change to the prompt, the checks or the model:
  python eval.py                                   # local qwen3.5:4b
  python eval.py --model groq:openai/gpt-oss-120b  # Groq
  python eval.py --model gemma4:e4b                # another Ollama model

Writes a report to data/eval/<time>_<model>.json
"""
import argparse
import json
import tempfile
import time
from datetime import datetime
from pathlib import Path

import worker

LABELS = Path("data/labels.jsonl")
EVAL_DIR = Path("data/eval")


def latest_labels() -> dict:
    labels = {}
    if LABELS.exists():
        for line in LABELS.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
                labels[entry["id"]] = entry
            except (json.JSONDecodeError, KeyError):
                continue
    return labels


def frames_for(record: dict) -> list[str]:
    """Quiet reels were classified with frames, so re-extract them the same way."""
    if not record.get("frames_used"):
        return []
    video = next(Path("data/reels").glob(f"{record['id']}.*mp4"), None)
    if video is None:
        return []
    with tempfile.TemporaryDirectory() as tmp:
        return worker.extract_frames(video, worker.duration_of(video), Path(tmp))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=worker.LOCAL_MODEL)
    args = parser.parse_args()

    labels = latest_labels()
    if not labels:
        print("No rated reels yet. Tap Right / Wrong under results in Telegram first.")
        return

    rows, right, total_s = [], 0, 0.0
    for rid, label in labels.items():
        path = worker.RESULTS / f"{rid}.json"
        if not path.exists():
            continue
        record = json.loads(path.read_text(encoding="utf-8"))
        started = time.time()
        try:
            new = worker.classify(record.get("caption", ""), record.get("uploader", ""),
                                  record.get("transcript", ""), frames_for(record), args.model,
                                  screen=record.get("screen_text", ""))
        except Exception as exc:
            print(f"  {rid}: error {exc}")
            continue
        seconds = time.time() - started
        total_s += seconds
        ok = new["kind"] == label["label"]
        right += ok
        rows.append({"id": rid, "expected": label["label"], "got": new["kind"], "ok": ok,
                     "seconds": round(seconds, 1), "topic": new.get("topic")})
        mark = "OK  " if ok else "MISS"
        print(f"  {mark} {rid}  expected {label['label']:<20} got {new['kind']:<20} {seconds:5.0f}s")

    if not rows:
        print("Rated reels have no saved results to re-run.")
        return
    acc = 100 * right / len(rows)
    print(f"\n{args.model}: kind accuracy {right}/{len(rows)} = {acc:.0f}%   "
          f"avg {total_s / len(rows):.0f} s per reel")

    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    out = EVAL_DIR / f"{datetime.now():%Y%m%d_%H%M}_{args.model.replace(':', '-').replace('/', '-')}.json"
    out.write_text(json.dumps({"model": args.model, "accuracy": acc, "n": len(rows), "rows": rows},
                              indent=2), encoding="utf-8")
    print(f"Report saved to {out}")


if __name__ == "__main__":
    main()
