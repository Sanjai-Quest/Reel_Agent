# Reel Agent: context for Claude Code

Read this first. It's the state of the project as of 21 Dec 2026, written so you don't need the chat history.

## What it is

A personal Telegram bot for saved Instagram reels. The owner shares a reel to the bot, the worker turns it into notes good enough to never rewatch it, plans it into the owner's free time and sends reminders. It also runs an events radar (hackathons and meetups), registration kits for starred events, and study plans built from PDFs, links or GitHub repos that creators DM after "comment PDF" reels.

Owner first: everything (library, planner, events, study plans) belongs to `OWNER_ID`. Guests can only share reels and read notes: results go to their own chat and `data/guests/<id>/`, never the owner's library or plan; their notes use a generic viewer profile, never the owner's `/me`. The worker sends to the right chat via a thread-local `_ctx` (chat, guest), runs the owner's reels first and only one guest reel per pass. Guest card buttons (`guests.card_rows`): Full notes `gn:`, Add to calendar `gcal:` (only when `actions.calendar_file(record, None)` returns a file, so no planner slot), Right/Wrong kind `gok:`/`gbad:`/`gfix:`. Guest ratings go to `data/guest_labels.jsonl` (keyed by guest and reel), never `labels.jsonl`; `/stats` adds a guest accuracy line.

Two guest modes (`guests.py`, mode and block list in `data/guest_settings.json`, `GUEST_MODE` sets the default):
- open (default, for the LinkedIn post): anyone who opens the bot becomes an open guest (`via: open`). Tight limits, all checked before any Instagram request: `OPEN_DAILY` 3 reels a day, `OPEN_TOTAL` lifetime cap (0 = none, the default), `OPEN_TRIES` 4 download tries a day (failed ones count), `OPEN_DAY_CAP` 8 downloads a day across all open guests (then "busy today", told once), reels up to `OPEN_MAX_S` 90 s and `OPEN_MAX_MB` 40 MB (yt-dlp `match_filter` + `max_filesize`; unknown length is refused), one link per message, one reel in flight. Flood control: over 5 messages a minute dropped, over 20 in 10 minutes muted for a day. Owner alerts at most 10 a day, each with a Block button.
- approval: visitors get the intro note once a day, then a one-line reply (at most once a minute); the owner's alert has a "Let them use it" button. People let in by the owner (`via: owner`) get `GUEST_DAILY` reels a day (default 10) and no open-mode limits.
`/guests` lists both kinds; `/guests open|approval` switches; `/guests block|unblock <id>`. Blocked people get no reply at all.

Repo: github.com/Sanjai-Quest/Reel_Agent (public). Runs 24/7 on an Azure for Students VM.

## Files

| File | What it does |
|---|---|
| `bot.py` | Telegram bot (python-telegram-bot v21, long polling). Downloads reels with yt-dlp into `data/reels`, appends to `data/inbox.jsonl`. All commands and button callbacks. Takes PDFs, links and GitHub repos as resources. |
| `worker.py` | Processes the queue: ffmpeg, OCR (RapidOCR), transcript (Groq Whisper, or local faster-whisper off the cloud), notes from Groq `openai/gpt-oss-120b` or Gemini, code checks, result card. Reels run on the main loop every 5 s; reminders, events, nudges and study sends run on a separate `housekeeping` thread. |
| `planner.py` | Free-time slots (`data/schedule.json`), packs tasks into slots (deadline, then urgency, then oldest), task states in `data/tasks.json`, sent-reminder keys in `data/reminded.json`. |
| `events.py` | Events radar: Devpost, Unstop, Devfolio, Luma (by location and followed calendars). Taste from liked Luma events, Groq picks similar ones. Weekend list. |
| `study.py` | Resources (PDF, link, GitHub) -> analysis -> study plans. Daily sets, hints, progress, streaks. GitHub repos that are folders of question CSVs (e.g. liquidslr/leetcode-company-wise-problems) ask company and period. |
| `actions.py` | Calendar files (.ics), notebooks from coding reels, site checks (RDAP + HTTPS), registration kits, "comment KEYWORD" detection. |
| `guests.py` | Guest list, open/approval mode, block list, open-mode limits and flood control, guest result folders and help text. |
| `welcome.py` | Bot description, /start and /help guide with setup checklist, visitor note. |
| `run_all.py` | Supervisor: starts bot and worker, restarts on crash, logs to `data/logs/`. |
| `eval.py` | Accuracy against the owner's ratings and side-by-side engine comparison. |
| `deploy/azure/` | `setup.sh` (install or update, idempotent), systemd unit, `reel` helper, `send-to-server.ps1` (laptop to server move). |

Everything the bot knows lives in `data/` (gitignored): `results/<id>.json` (one per reel, `ev_*` for events), `resources/`, `study/`, `labels.jsonl`, `me.md`, `events.json`, `event_taste.json`.

Reel kinds (17): hackathon_or_event, internship_or_job, career_advice, coding_tutorial, concept_explainer, tool_or_repo, course_or_resource, ai_news, content_creation, productivity, self_improvement, finance, place, recipe, fitness, entertainment, other.

## Rules we keep

- Model output is checked in code before the owner sees it. A deadline is kept only if its exact source words are in the reel. Links and domains must appear in the reel (invented ones become `[unverified link]`). Items must match 60% of their name words, code 50% of identifiers. Urgency comes from the deadline. Study-plan links come only from the document.
- The agent never submits, registers or pays for the owner. It drafts, plans and reminds.
- Downloads use cookies from a spare Instagram account, never the owner's main account.
- Never commit `.env`, `cookies.txt` or `data/`. Never print keys in logs or messages.
- Read files with `split("\n")`, not `splitlines()`. Captions can contain U+2028, which once split a queue line and made a reel vanish silently.
- Groq free tier: about 8k tokens a minute on gpt-oss-120b. On 429, wait the time in Groq's message and retry.
- Check a model or API is still live before building on it. Things that were removed in 2026 and broke us: Groq `groq/compound` and `compound-mini` (shut down Sept 21; web search now uses `tools: [{"type": "browser_search"}]` on gpt-oss), GitHub Models (retired July 30).
- Groq and Gemini refuse requests from Hong Kong. The student subscription allows only: indiasouthcentral, austriaeast, eastasia, indonesiacentral, koreacentral. The VM is in India South Central.
- User-facing text (bot messages, README) should read like a person wrote it: plain words, no em dashes, no hype.

## Deploying

Code changes: commit and push to `main`, then on the server run `reel update` (pulls, installs requirements-cloud.txt, restarts the service).

Server: Ubuntu 24.04, Standard_B2ats_v2 (2 vCPU, 1 GiB RAM, 2 GiB swap), 64 GiB disk, India South Central, clock set to Asia/Kolkata. `ssh -i ~/.ssh/reel-agent_key.pem azureuser@<ip>`, app in `~/reel-agent`, service `reel-agent`. `CLOUD=1` there: no local models, videos deleted after processing.

`.env` keys: BOT_TOKEN, OWNER_ID, GROQ_API_KEY, COOKIES_FILE, optional GEMINI_API_KEY, PRIMARY (groq or gemini; the server runs groq first), GEMINI_MODEL, GEMINI_BUDGET_S (total seconds Gemini gets before Groq takes over, default 100), DIGEST_TIME, EVENTS_TIME, WEEKEND_TIME, CPU_SHARE (laptop), REPO_URL, GUEST_DAILY, VISITOR_ALERTS (0 = no "someone opened your bot" messages), GUEST_MODE (open or approval), OPEN_DAILY, OPEN_TOTAL, OPEN_TRIES, OPEN_DAY_CAP, OPEN_MAX_S, OPEN_MAX_MB.

Debugging on the server: `reel status`, `reel logs`, `tail -n 30 ~/reel-agent/data/logs/worker.log`, and `py-spy dump --pid $(pgrep -f worker.py)` to see where the worker is.

## Numbers worth knowing

- Groq notes take 2 to 3 seconds; Gemini 20 to 75 seconds a reel; the local Qwen3.5 4B about 4 minutes on the owner's laptop (i5-1235U).
- On the owner's test reels, Groq got the kind right on 4 of 5, local on 2 of 5.
- The company-wise LeetCode repo has 470 company folders, 5 CSVs each (30 days, 3 months, 6 months, more than 6 months, all). Zoho, all time: 140 questions (47 easy, 79 medium, 14 hard).

## Ideas not built yet

- Weekly report in Telegram (saved, finished, skipped, what the agent did).
- Web dashboard (Next.js on Vercel + a small FastAPI on the VM, Telegram login): library, study plan progress, calendar, events board, settings. Telegram stays the input and notification channel.
- A backup engine when Groq is rate-limited (OpenRouter free models were the candidate).
- Multi-user would need per-user data, a database and a different way to download reels at scale.

## For the portfolio

One-line pitch: a Telegram agent that turns saved Instagram reels into notes, plans them into your free time, finds hackathons, and turns creators' LeetCode PDFs into daily study plans.

Show: the result card, Full notes, a daily LeetCode set with ✅ ⏭ 🤔 buttons, the company picker for the GitHub repo, the events radar, the architecture diagram from README.md. Stack: Python, python-telegram-bot, yt-dlp, ffmpeg, RapidOCR, Whisper, Groq (gpt-oss-120b), Gemini, pypdf, systemd on Azure. A good engineering story: the U+2028 caption bug found with a py-spy dump on the server.
