"""
Resources you get after commenting on a reel (a PDF, or a link), and study plans made from them.

  read_pdf / read_link   -> text + the links inside (a PDF's clickable links are read too)
  analyze                -> what it is (question list, roadmap, course list, cheatsheet, other),
                            a summary, and every item it lists, exactly as listed
  make_plan              -> your answers (how many a day, which order, which days) -> an ordered plan
  today / mark / hint    -> the daily set, progress, and hints when you're stuck (never full solutions)

Files: data/resources/<id>.json, data/study/<id>.json
"""
import hashlib
import io
import json
import os
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

import planner

DATA = Path("data")
RESOURCES = DATA / "resources"
PLANS = DATA / "study"
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
CHUNK = 6000          # characters per Groq call (the free tier allows ~8k tokens a minute)
MAX_TEXT = 60000      # longer documents: the first ~25 pages are used, and the notes say so
PLANNABLE = {"question_list", "roadmap", "course_list"}
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126 Safari/537.36"}


# ---------- reading ----------

def read_pdf(data: bytes) -> tuple[str, list[str]]:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    texts, links = [], []
    for page in reader.pages:
        texts.append(page.extract_text() or "")
        for annot in page.get("/Annots") or []:
            try:
                uri = annot.get_object().get("/A", {}).get("/URI")
            except Exception:
                uri = None
            if uri and str(uri).startswith("http") and str(uri) not in links:
                links.append(str(uri))
    return "\n".join(texts), links


def _drive_direct(url: str) -> str:
    m = re.search(r"drive\.google\.com/(?:file/d/|open\?id=|uc\?id=)([\w-]+)", url)
    return f"https://drive.google.com/uc?export=download&id={m.group(1)}" if m else url


def read_link(url: str) -> tuple[str, list[str], str]:
    """(text, links, kind) for a PDF or web page link."""
    r = requests.get(_drive_direct(url), headers=UA, timeout=40, allow_redirects=True)
    r.raise_for_status()
    ctype = r.headers.get("content-type", "")
    if "pdf" in ctype or r.content[:4] == b"%PDF":
        text, links = read_pdf(r.content)
        return text, links, "pdf"
    html = r.text
    links = list(dict.fromkeys(re.findall(r'href="(https?://[^"#]+)"', html)))[:400]
    html = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h\d|tr)>", "\n", html)
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", text)).strip()
    return text, links, "page"


# ---------- understanding ----------

def _groq_json(prompt: str, schema: dict, name: str, tries: int = 4) -> dict:
    if not GROQ_API_KEY:
        raise RuntimeError("needs GROQ_API_KEY in .env")
    body = {"model": GROQ_MODEL, "messages": [{"role": "user", "content": prompt}], "temperature": 0,
            "reasoning_effort": "low",
            "response_format": {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": schema}}}
    for attempt in range(tries):
        r = requests.post(GROQ_URL, headers={"Authorization": f"Bearer {GROQ_API_KEY}"}, json=body, timeout=120)
        if r.status_code == 429 and attempt < tries - 1:   # free tier: wait as long as Groq asks
            m = re.search(r"try again in ([\d.]+)(m?s)", r.text)
            wait = float(m.group(1)) / (1000 if m and m.group(2) == "ms" else 1) if m else 20
            time.sleep(min(wait + 1, 90))
            continue
        if not r.ok:
            raise RuntimeError(f"Groq {r.status_code}: {r.text[:150]}")
        return json.loads(r.json()["choices"][0]["message"]["content"])
    raise RuntimeError("Groq stayed busy; try again in a minute")


ITEM = {"type": "object", "properties": {
    "name": {"type": "string"}, "group": {"type": "string"},
    "difficulty": {"type": "string", "enum": ["easy", "medium", "hard", ""]}, "link": {"type": "string"}},
    "required": ["name", "group", "difficulty", "link"], "additionalProperties": False}

HEAD_SCHEMA = {"type": "object", "properties": {
    "title": {"type": "string"},
    "kind": {"type": "string", "enum": ["question_list", "roadmap", "course_list", "cheatsheet", "other"]},
    "summary": {"type": "string"},
    "key_points": {"type": "array", "items": {"type": "string"}},
    "items": {"type": "array", "items": ITEM}},
    "required": ["title", "kind", "summary", "key_points", "items"], "additionalProperties": False}

ITEMS_SCHEMA = {"type": "object", "properties": {"items": {"type": "array", "items": ITEM}},
                "required": ["items"], "additionalProperties": False}

RULES = """Rules for items:
- List every item the text lists (questions, topics, courses, steps), in the order it lists them.
- name: exactly as written. group: the section/pattern/topic heading it sits under ("" if none).
- difficulty: easy/medium/hard only if the text says it (or tags it E/M/H), else "".
- link: only a URL that appears in the text or the LINKS list next to this item, else "". Never invent one.
- Skip ads, promos, "follow me", contact details."""


def _items_from_leetcode_links(links: list[str]) -> list[dict]:
    seen, out = set(), []
    for url in links:
        m = re.search(r"leetcode\.com/problems/([a-z0-9-]+)", url)
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            out.append({"name": m.group(1).replace("-", " ").title(), "group": "", "difficulty": "",
                        "link": f"https://leetcode.com/problems/{m.group(1)}/"})
    return out


def analyze(text: str, links: list[str], source: str) -> dict:
    """The resource as structured notes. Long texts are read in chunks; items are merged in order."""
    text = re.sub(r"[ \t]+", " ", text).strip()
    truncated = len(text) > MAX_TEXT
    text = text[:MAX_TEXT]
    chunks = [text[i:i + CHUNK] for i in range(0, len(text), CHUNK)] or [""]
    link_note = "\n".join(links[:150])
    head = _groq_json(
        f"You read a resource someone got from an Instagram creator ({source}). Describe it and list its items.\n\n"
        f"{RULES}\n\ntitle: a short name for the resource. kind: question_list (interview/coding questions), "
        "roadmap (ordered topics to learn), course_list (courses/videos/books), cheatsheet (reference to keep), "
        "other.\nsummary: 2 sentences. key_points: up to 6 facts it teaches or claims.\n\n"
        f"LINKS IN THE DOCUMENT:\n{link_note or '(none)'}\n\nTEXT (part 1 of {len(chunks)}):\n{chunks[0]}",
        HEAD_SCHEMA, "resource")
    items = head["items"]
    for n, chunk in enumerate(chunks[1:], 2):
        more = _groq_json(f"Continue listing items from this document, part {n} of {len(chunks)}.\n\n{RULES}\n\n"
                          f"LINKS IN THE DOCUMENT:\n{link_note or '(none)'}\n\nTEXT:\n{chunk}",
                          ITEMS_SCHEMA, "items")
        items += more["items"]
    # LeetCode lists often keep the problems only as clickable links
    lc = _items_from_leetcode_links(links)
    if len(lc) > len(items):
        items = lc
    allowed = set(links) | set(re.findall(r"https?://\S+", text))
    clean, seen = [], set()
    for it in items:
        key = it["name"].strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        if it["link"] and it["link"] not in allowed and not it["link"].startswith("https://leetcode.com/problems/"):
            it["link"] = ""   # a link the document doesn't contain is dropped, not guessed
        clean.append(it)
    # an item left without a link gets the document's own link whose slug matches its name
    unused = [u for u in links if u not in {i["link"] for i in clean}]
    for it in clean:
        if it["link"]:
            continue
        words = set(re.findall(r"[a-z0-9]+", it["name"].lower()))
        for u in unused:
            slug = set(re.findall(r"[a-z0-9]+", u.rstrip("/").rsplit("/", 1)[-1].lower()))
            if words and len(words & slug) / len(words) >= 0.6:
                it["link"] = u
                unused.remove(u)
                break
    head["items"] = clean
    head["truncated"] = truncated
    return head


def save_resource(analysis: dict, origin: str, raw_chars: int) -> dict:
    rid = "res_" + hashlib.sha1(f"{origin}:{analysis['title']}".encode()).hexdigest()[:10]
    res = {"id": rid, "origin": origin, "chars": raw_chars, "added": datetime.now().isoformat(timespec="minutes"),
           "reel_id": None, **analysis}
    RESOURCES.mkdir(parents=True, exist_ok=True)
    (RESOURCES / f"{rid}.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    return res


def load_resource(res_id: str) -> dict | None:
    path = RESOURCES / f"{res_id}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def save(obj: dict, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{obj['id']}.json").write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def resource_text(res: dict) -> str:
    kinds = {"question_list": "question list", "roadmap": "roadmap", "course_list": "course list",
             "cheatsheet": "cheatsheet", "other": "resource"}
    items = res["items"]
    groups = list(dict.fromkeys(i["group"] for i in items if i["group"]))
    diff = {d: sum(i["difficulty"] == d for i in items) for d in ("easy", "medium", "hard")}
    lines = [f"\U0001f4c4 {res['title']} ({kinds.get(res['kind'], 'resource')})", "", res["summary"]]
    if items:
        line = f"\n{len(items)} items"
        if groups:
            line += f", {len(groups)} groups: " + ", ".join(groups[:8]) + ("..." if len(groups) > 8 else "")
        if any(diff.values()):
            line += f"\nEasy {diff['easy']} \u00b7 Medium {diff['medium']} \u00b7 Hard {diff['hard']}"
        lines.append(line)
    if res.get("key_points"):
        lines += ["", "KEY POINTS"] + [f"\u2022 {k}" for k in res["key_points"]]
    if res.get("truncated"):
        lines += ["", "(Long document: I read the first ~25 pages.)"]
    return "\n".join(lines)


# ---------- plans ----------

def setup_questions(kind: str, ranked: bool = False) -> list[tuple[str, str, list[tuple[str, str]]]]:
    """(key, question, [(label, value)]) asked one at a time with buttons."""
    days = ("days", "Which days?", [("Every day", "all"), ("Weekdays", "weekdays"), ("Only my free slots", "slots")])
    if kind == "question_list":
        first = (("Most asked first", "listed"),) if ranked else (("As listed", "listed"),)
        return [("per_day", "How many questions a day?", [("1", "1"), ("2", "2"), ("3", "3"), ("5", "5")]),
                ("order", "In which order?", [first[0], ("Topic by topic", "pattern"), ("Easy \u2192 Hard", "difficulty"),
                                              ("Mixed, like real interviews", "mixed")]),
                days]
    return [("per_day", "How fast?", [("1 a day", "1"), ("2 a day", "2"), ("1 every 2 days", "0.5"),
                                       ("1 a week", "0.15")]),
            days]


def _ordered(items: list[dict], order: str) -> list[dict]:
    rank = {"easy": 0, "medium": 1, "hard": 2, "": 1}
    idx = list(range(len(items)))
    if order == "difficulty":
        idx.sort(key=lambda i: (rank[items[i]["difficulty"]], i))
    elif order == "pattern":
        first = {}
        for i in idx:
            first.setdefault(items[i]["group"], i)
        idx.sort(key=lambda i: (first[items[i]["group"]], rank[items[i]["difficulty"]], i))
    elif order == "mixed":   # round-robin across groups, so consecutive days hit different patterns
        groups = {}
        for i in idx:
            groups.setdefault(items[i]["group"], []).append(i)
        queues, idx = list(groups.values()), []
        while any(queues):
            for q in queues:
                if q:
                    idx.append(q.pop(0))
    return [dict(items[i], n=k + 1, status="todo") for k, i in enumerate(idx)]


def make_plan(res: dict, answers: dict) -> dict:
    plan = {"id": "plan_" + res["id"][4:], "resource_id": res["id"], "title": res["title"], "kind": res["kind"],
            "per_day": float(answers.get("per_day", 1)), "order": answers.get("order", "listed"),
            "days": answers.get("days", "all"), "started": date.today().isoformat(), "paused": False,
            "items": _ordered(res["items"], answers.get("order", "listed")), "sent": {}, "quiet_days": 0}
    save(plan, PLANS)
    return plan


def load_plan(pid: str) -> dict | None:
    path = PLANS / f"{pid}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def all_plans() -> list[dict]:
    out = []
    for path in sorted(PLANS.glob("*.json")) if PLANS.exists() else []:
        try:
            out.append(json.loads(path.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            continue
    return out


def progress(plan: dict) -> tuple[int, int]:
    return sum(i["status"] == "done" for i in plan["items"]), len(plan["items"])


def streak(plan: dict) -> int:
    done_days = {i.get("done_on") for i in plan["items"] if i.get("done_on")}
    day, n = date.today(), 0
    if day.isoformat() not in done_days:
        day -= timedelta(days=1)
    while day.isoformat() in done_days:
        n += 1
        day -= timedelta(days=1)
    return n


def study_day(plan: dict, day: date) -> bool:
    if plan["paused"]:
        return False
    if plan["days"] == "weekdays":
        return day.weekday() < 5
    if plan["days"] == "slots":
        slots, _ = planner.load_slots()
        return any(day.weekday() in s["days"] for s in slots)
    return True


def send_time(day: date) -> str:
    """Start of your first free slot that day, else 8:30 pm."""
    slots, _ = planner.load_slots()
    starts = sorted(s["start"] for s in slots if day.weekday() in s["days"])
    return starts[0] if starts else "20:30"


def today_items(plan: dict, day: date | None = None) -> list[dict]:
    """The next unfinished items. Slow paces (less than 1 a day) give one item every few days."""
    day = day or date.today()
    per = plan["per_day"]
    if per < 1:
        every = round(1 / per)
        if (day - date.fromisoformat(plan["started"])).days % every:
            return []
        per = 1
    todo = [i for i in plan["items"] if i["status"] == "todo"]
    return todo[:int(per)]


def mark(plan: dict, n: int, status: str) -> dict | None:
    for item in plan["items"]:
        if item["n"] == n:
            item["status"] = status
            if status == "done":
                item["done_on"] = date.today().isoformat()
            plan["quiet_days"] = 0
            save(plan, PLANS)
            return item
    return None


def day_message(plan: dict, items: list[dict]) -> tuple[str, list[list[dict]]]:
    done, total = progress(plan)
    day_no = (date.today() - date.fromisoformat(plan["started"])).days + 1
    lines = [f"\U0001f4da Day {day_no} \u00b7 {plan['title']} ({done}/{total})"]
    s = streak(plan)
    if s >= 2:
        lines[0] += f" \u00b7 \U0001f525 {s}-day streak"
    rows = []
    for k, it in enumerate(items, 1):
        bits = " \u00b7 ".join(b for b in (it["group"], it["difficulty"].title()) if b)
        lines.append(f"\n{k}. {it['name']}" + (f"  ({bits})" if bits else ""))
        if it["link"]:
            lines.append(f"   {it['link']}")
        rows.append([{"text": f"\u2705 {k}", "callback_data": f"st:{plan['id']}:{it['n']}:done"},
                     {"text": f"\u23ed {k}", "callback_data": f"st:{plan['id']}:{it['n']}:later"},
                     {"text": f"\U0001f914 Stuck {k}", "callback_data": f"st:{plan['id']}:{it['n']}:hint"}])
    lines.append("\n\u2705 solved \u00b7 \u23ed tomorrow \u00b7 \U0001f914 a hint (not the answer)")
    return "\n".join(lines), rows


HINT_SCHEMA = {"type": "object", "properties": {
    "approach": {"type": "string"}, "key_idea": {"type": "string"}, "watch_out": {"type": "string"}},
    "required": ["approach", "key_idea", "watch_out"], "additionalProperties": False}


def hint(plan: dict, item: dict) -> str:
    if item.get("hint"):
        return item["hint"]
    h = _groq_json(
        f"Give a hint, not a solution, for this {('interview question' if plan['kind'] == 'question_list' else 'topic')}"
        f": \"{item['name']}\"" + (f" (pattern/section: {item['group']})" if item["group"] else "") +
        ". approach: 1-2 sentences naming the technique and why it fits. key_idea: the one insight that unlocks it. "
        "watch_out: one edge case or common mistake. No code, no step-by-step solution. If you don't recognise the "
        "exact problem, say so in approach and give general advice for the pattern.", HINT_SCHEMA, "hint")
    text = f"\U0001f914 {item['name']}\n\nApproach: {h['approach']}\nKey idea: {h['key_idea']}\nWatch out: {h['watch_out']}"
    item["hint"] = text
    save(plan, PLANS)
    return text


# ---------- GitHub repos (e.g. company-wise LeetCode lists) ----------

GH_REPO = re.compile(r"github\.com/([\w.-]+)/([\w.-]+)")


def clean_url(url: str) -> str:
    """Drop tracking junk (utm_*, fbclid...) from links that came through Instagram DMs."""
    base, _, query = url.partition("?")
    keep = [q for q in query.split("&") if q and not re.match(r"(utm_\w+|fbclid|igsh|si)=", q)]
    return base + ("?" + "&".join(keep) if keep else "")


def github_repo(url: str) -> tuple[str, str] | None:
    m = GH_REPO.search(url)
    if not m or m.group(1) in ("orgs", "topics", "sponsors"):
        return None
    return m.group(1), m.group(2).removesuffix(".git")


def _gh(path: str) -> dict | list:
    r = requests.get(f"https://api.github.com/{path}", headers={"Accept": "application/vnd.github+json", **UA},
                     timeout=30)
    if r.status_code == 403 and "rate limit" in r.text.lower():
        raise RuntimeError("GitHub's hourly limit for this server is used up; try again in an hour")
    r.raise_for_status()
    return r.json()


def raw_file(owner: str, repo: str, branch: str, path: str) -> str:
    r = requests.get(f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{requests.utils.quote(path)}",
                     headers=UA, timeout=30)
    r.raise_for_status()
    return r.content.decode("utf-8", "replace")


QUESTION_HEADER = re.compile(r"(title|question|problem|name)", re.I)


def github_collection(url: str) -> dict:
    """{'mode': 'collection', owner, repo, branch, folders: {name: [csv files]}} when the repo is many folders of
    question CSVs (one per company/topic); otherwise {'mode': 'text', text, links} from its README."""
    owner, repo = github_repo(url)
    info = _gh(f"repos/{owner}/{repo}")
    branch = info.get("default_branch", "main")
    tree = _gh(f"repos/{owner}/{repo}/git/trees/{branch}?recursive=1").get("tree", [])
    csvs = [t["path"] for t in tree if t["type"] == "blob" and t["path"].lower().endswith(".csv") and "/" in t["path"]]
    folders: dict[str, list[str]] = {}
    for path in csvs:
        top, _, rest = path.partition("/")
        folders.setdefault(top, []).append(rest)
    if len(folders) >= 5:
        sample_folder = next(iter(folders))
        header = raw_file(owner, repo, branch, f"{sample_folder}/{sorted(folders[sample_folder])[0]}").split("\n", 1)[0]
        if QUESTION_HEADER.search(header):
            return {"mode": "collection", "owner": owner, "repo": repo, "branch": branch,
                    "description": info.get("description") or "",
                    "folders": {k: sorted(v) for k, v in sorted(folders.items(), key=lambda kv: kv[0].lower())}}
    readme = next((t["path"] for t in tree if t["path"].lower() in ("readme.md", "readme.rst", "readme.txt")), None)
    text = raw_file(owner, repo, branch, readme) if readme else (info.get("description") or "")
    links = list(dict.fromkeys(re.findall(r"https?://[^\s)\]>\"']+", text)))
    return {"mode": "text", "text": f"{info.get('full_name')}: {info.get('description') or ''}\n\n{text}",
            "links": links}


def csv_items(text: str) -> list[dict]:
    """Rows of a question CSV -> plan items (most-asked order kept as listed)."""
    import csv
    rows = list(csv.DictReader(io.StringIO(text)))
    items = []
    for row in rows:
        low = {k.lower().strip(): (v or "").strip() for k, v in row.items() if k}
        name = low.get("title") or low.get("question") or low.get("problem") or low.get("name")
        if not name:
            continue
        diff = low.get("difficulty", "").lower()
        topics = low.get("topics") or low.get("tags") or ""
        link = low.get("link") or low.get("url") or ""
        items.append({"name": name, "group": topics.split(",")[0].strip() if topics else "",
                      "difficulty": diff if diff in ("easy", "medium", "hard") else "",
                      "link": link if link.startswith("http") else "", "frequency": low.get("frequency", "")})
    return items


def period_label(file: str) -> str:
    name = re.sub(r"^\d+\.\s*", "", file.rsplit("/", 1)[-1]).removesuffix(".csv").removesuffix(".CSV")
    return name.replace("_", " ").strip() or file


def collection_resource(info: dict, origin: str) -> dict:
    res = {"id": "res_" + hashlib.sha1(origin.encode()).hexdigest()[:10], "origin": origin,
           "added": datetime.now().isoformat(timespec="minutes"), "reel_id": None, "kind": "question_list",
           "title": f"{info['repo'].replace('-', ' ')}", "summary": info.get("description", ""),
           "key_points": [], "items": [], "collection": {k: info[k] for k in ("owner", "repo", "branch", "folders")}}
    save(res, RESOURCES)
    return res


def pick_folder(res: dict, folder: str, file: str) -> dict:
    c = res["collection"]
    items = csv_items(raw_file(c["owner"], c["repo"], c["branch"], f"{folder}/{file}"))
    res.update({"items": items, "picked": {"folder": folder, "file": file},
                "title": f"{folder} \u00b7 {period_label(file)} ({len(items)} question{'' if len(items) == 1 else 's'})",
                "summary": f"LeetCode questions asked at {folder} ({period_label(file).lower()}), most asked first."})
    save(res, RESOURCES)
    return res


def match_folders(res: dict, typed: str) -> list[str]:
    typed = typed.strip().lower()
    names = list(res["collection"]["folders"])
    exact = [n for n in names if n.lower() == typed]
    return exact or [n for n in names if typed in n.lower()][:8]
