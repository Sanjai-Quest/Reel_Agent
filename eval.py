"""
Test the engines on your own reels.

Accuracy test (kind vs your Right/Wrong ratings):
  python eval.py                                   # local qwen3.5:4b
  python eval.py --model gemini                    # Gemini (first model that works on your key)
  python eval.py --model groq:openai/gpt-oss-120b  # Groq

Side-by-side comparison of Gemini, Groq and local on the same reels:
  python eval.py --compare              # all three (local is slow and heats the laptop)
  python eval.py --compare --no-local   # Gemini vs Groq only
  python eval.py --compare --limit 5    # only the 5 most recent reels

Rated reels are used when you have ratings; otherwise the most recent reels (quality only, no accuracy).
Reports go to data/eval/ (a .json with numbers and a .md you can read side by side).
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
GROQ_DEFAULT = f"groq:{worker.GROQ_MODEL}"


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


def video_of(rid: str) -> Path | None:
    return next(Path("data/reels").glob(f"{rid}.*mp4"), None)


def frames_for(record: dict) -> list[str]:
    """Quiet reels were classified with frames, so re-extract them the same way."""
    if not record.get("frames_used"):
        return []
    video = video_of(record["id"])
    if video is None:
        return []
    with tempfile.TemporaryDirectory() as tmp:
        return worker.extract_frames(video, worker.duration_of(video), Path(tmp))


def run_engine(engine: str, record: dict) -> dict:
    """Runs one engine on one saved reel. Groq/local reuse the saved transcript + screen text."""
    caption, uploader = record.get("caption", ""), record.get("uploader", "")
    if engine.startswith("gemini"):
        video = video_of(record["id"])
        if video is None:
            raise RuntimeError("video file missing")
        model = engine.split(":", 1)[1] if ":" in engine else None
        return worker.classify_gemini(video, caption, uploader, model)
    if not record.get("transcript") and not record.get("screen_text"):
        raise RuntimeError("no saved transcript/screen text (processed by Gemini); reprocess with Groq first")
    return worker.classify(caption, uploader, record.get("transcript", ""), frames_for(record), engine,
                           screen=record.get("screen_text", ""))


def pick_reels(labels: dict, limit: int | None) -> list[dict]:
    results = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in worker.RESULTS.glob("*.json")}
    ids = [rid for rid in labels if rid in results] or sorted(
        results, key=lambda r: results[r].get("processed_at", ""), reverse=True)
    if limit:
        ids = ids[:limit]
    return [results[rid] for rid in ids]


def short(out: dict) -> dict:
    draft = out.get("done_for_you") or {}
    return {"kind": out.get("kind"), "topic": out.get("topic"), "tldr": out.get("tldr"),
            "lesson": len(out.get("lesson") or []), "items": len(out.get("items") or []),
            "steps": len(out.get("steps") or []), "draft": bool(draft.get("content")),
            "quiz": len(out.get("flashcards") or []), "for_you": out.get("for_you"),
            "first_lesson_point": (out.get("lesson") or [""])[0]}


def compare(engines: list[str], reels: list[dict], labels: dict) -> None:
    rows = []
    for record in reels:
        rid, expected = record["id"], labels.get(record["id"], {}).get("label")
        print(f"\n{rid}  expected: {expected or '(not rated)'}  [{record.get('topic', '')}]")
        row = {"id": rid, "url": record.get("url"), "expected": expected, "engines": {}}
        for engine in engines:
            started = time.time()
            try:
                out = short(run_engine(engine, record))
                out["seconds"] = round(time.time() - started, 1)
                out["ok"] = (out["kind"] == expected) if expected else None
                mark = "" if expected is None else ("OK  " if out["ok"] else "MISS")
                print(f"  {engine:<28} {mark} {out['kind']:<20} {out['seconds']:6.1f}s  "
                      f"lesson {out['lesson']}  items {out['items']}  draft {'y' if out['draft'] else 'n'}")
            except Exception as exc:
                out = {"error": str(exc)[:200], "seconds": round(time.time() - started, 1)}
                print(f"  {engine:<28} error: {out['error'][:120]}")
            row["engines"][engine] = out
        rows.append(row)

    print("\n=== Summary ===")
    summary = {}
    for engine in engines:
        outs = [r["engines"][engine] for r in rows if "error" not in r["engines"][engine]]
        rated = [o for o in outs if o.get("ok") is not None]
        right = sum(1 for o in rated if o["ok"])
        avg = sum(o["seconds"] for o in outs) / len(outs) if outs else 0
        acc = f"{right}/{len(rated)} = {100 * right / len(rated):.0f}%" if rated else "n/a (no ratings)"
        errors = len(rows) - len(outs)
        summary[engine] = {"accuracy": acc, "avg_s": round(avg, 1), "errors": errors,
                           "avg_lesson": round(sum(o["lesson"] for o in outs) / len(outs), 1) if outs else 0,
                           "avg_items": round(sum(o["items"] for o in outs) / len(outs), 1) if outs else 0}
        print(f"  {engine:<28} accuracy {acc:<18} avg {avg:5.1f}s  errors {errors}  "
              f"lesson pts {summary[engine]['avg_lesson']}  items {summary[engine]['avg_items']}")

    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    (EVAL_DIR / f"compare_{stamp}.json").write_text(
        json.dumps({"engines": engines, "summary": summary, "rows": rows}, indent=2, ensure_ascii=False), encoding="utf-8")
    md = [f"# Engine comparison {stamp}", "", "| Engine | Kind accuracy | Avg time | Errors | Lesson points | Items |",
          "|---|---|---|---|---|---|"]
    md += [f"| {e} | {v['accuracy']} | {v['avg_s']} s | {v['errors']} | {v['avg_lesson']} | {v['avg_items']} |"
           for e, v in summary.items()]
    for r in rows:
        md += ["", f"## {r['id']}  (your label: {r['expected'] or 'not rated'})", r["url"] or "", ""]
        for engine, o in r["engines"].items():
            if "error" in o:
                md += [f"**{engine}**: error: {o['error']}", ""]
                continue
            md += [f"**{engine}** ({o['seconds']} s): *{o['kind']}*, {o['topic']}",
                   f"- TL;DR: {o['tldr']}", f"- First lesson point: {o['first_lesson_point']}",
                   f"- For you: {o['for_you']}",
                   f"- lesson {o['lesson']} pts, items {o['items']}, steps {o['steps']}, "
                   f"draft {'yes' if o['draft'] else 'no'}, quiz {o['quiz']}", ""]
    report = EVAL_DIR / f"compare_{stamp}.md"
    report.write_text("\n".join(md), encoding="utf-8")
    print(f"\nSide-by-side report: {report}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=worker.LOCAL_MODEL)
    parser.add_argument("--compare", action="store_true")
    parser.add_argument("--no-local", action="store_true")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()

    labels = latest_labels()
    reels = pick_reels(labels, args.limit)
    if not reels:
        print("No processed reels yet.")
        return

    if args.compare:
        engines = []
        if worker.GEMINI_API_KEY:
            engines.append("gemini")
        if worker.GROQ_API_KEY:
            engines.append(GROQ_DEFAULT)
        if not args.no_local:
            engines.append(worker.LOCAL_MODEL)
        compare(engines, reels, labels)
        return

    if not labels:
        print("No rated reels yet. Tap Right / Wrong under results in Telegram, or use --compare.")
        return
    rows, right, total_s = [], 0, 0.0
    for record in reels:
        label = labels[record["id"]]
        started = time.time()
        try:
            new = run_engine(args.model, record)
        except Exception as exc:
            print(f"  {record['id']}: error {exc}")
            continue
        seconds = time.time() - started
        total_s += seconds
        ok = new["kind"] == label["label"]
        right += ok
        rows.append({"id": record["id"], "expected": label["label"], "got": new["kind"], "ok": ok,
                     "seconds": round(seconds, 1), "topic": new.get("topic")})
        print(f"  {'OK  ' if ok else 'MISS'} {record['id']}  expected {label['label']:<20} got {new['kind']:<20} {seconds:5.0f}s")
    if not rows:
        print("Nothing could be re-run.")
        return
    acc = 100 * right / len(rows)
    print(f"\n{args.model}: kind accuracy {right}/{len(rows)} = {acc:.0f}%   avg {total_s / len(rows):.0f} s per reel")
    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    out = EVAL_DIR / f"{datetime.now():%Y%m%d_%H%M}_{args.model.replace(':', '-').replace('/', '-')}.json"
    out.write_text(json.dumps({"model": args.model, "accuracy": acc, "n": len(rows), "rows": rows}, indent=2),
                   encoding="utf-8")
    print(f"Report saved to {out}")


if __name__ == "__main__":
    main()
