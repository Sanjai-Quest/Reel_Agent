# Reel Agent

A personal agent for saved Instagram reels. Share a reel to a Telegram bot and it
turns it into a lesson good enough that you don't need to rewatch it:

- **the idea**, taught step by step (examples rebuilt, not squashed into a line)
- **facts, every listed item, steps and code** pulled from the audio and the text on screen
- **why it works** (added context, clearly labelled as not from the reel)
- **for you**: applied to your own projects and goals (`/me` tells it who you are)
- **done for you**: a draft, template, checklist or starter code it writes for you
- **related reels** you saved before, and a **quiz** so it sticks

Runs on a laptop. Engines, in order: **Gemini** watches the video itself (picture and
sound); if it fails, **Groq** works from OCR + Whisper text; offline, a **local model**
(Qwen3.5 4B via Ollama). `python eval.py --compare` runs all three on the same reels.

## How it works

```
Instagram -> Share -> Telegram bot -> download (yt-dlp)
          -> on-screen text (OCR, a frame every ~2 s) + audio transcript (Whisper)
          -> notes + kind + urgency (Groq gpt-oss-120b, or local Qwen3.5 4B)
          -> code checks -> Telegram message with Full notes / Right / Wrong buttons
```

Code checks run on every result, whatever the model:

- a deadline is kept only if its exact words appear in the reel
- links, domains, listed items and code must appear in the reel (no made-up URLs or tools)
- urgency is computed from the deadline, not guessed

## Use

| In Telegram | What happens |
|---|---|
| share or paste a reel link | downloaded and processed, result in seconds (Groq) or about a minute (local) |
| type any words | search your saved reels; results open in Instagram |
| `/kinds` `/recent` | browse by kind, or newest first |
| `/stats` | accuracy from your Right/Wrong ratings, average time |
| `/slots weekdays 8:30pm-9:30pm, sat-sun 5pm-7pm` | your free time; reels are planned into it (deadlines first, then urgency, then oldest) |
| `/today` `/week` | the plan; a reminder arrives when each slot starts, plus a morning plan at 8 am |
| Done / Later / Skip buttons | mark a reel done, push it to your next slot, or drop it from the plan |
| 📅 / 🧪 / 🛡 under Full notes | calendar file for the deadline and slot, a Jupyter notebook from a coding reel, a domain-age and HTTPS check for sites a reel names |
| `/events` | events radar: open hackathons from Devpost, Unstop and Devfolio, plus Luma events near you, that fit you (online or your cities, your topics), checked every morning at 9; ⭐ Plan fits one into your slots before it closes, ✖ hides it |
| `/plans` | every event you starred, when it's planned, and buttons for its page, registration kit and ✅ registered |
| ⭐ Plan on an event | a lasting "Planned" message with the slot and deadline, 🔗 event page, 📝 registration kit (bio, why-join, idea pitches, team names, skills and a checklist, written from `/me`, tap to copy), 📅 calendar, ✅ registered, ↩️ unplan. Starred events you haven't marked registered get a nudge at 8 pm the evening before they close and at 9 am on the day (meetups: 3 hours before), even outside your slots |
| "Comment PDF to get it" reels | spotted automatically (caption, screen text or audio): the card says `🔑 Comment "PDF" on the reel to get it` with 💬 Open reel to comment. When the creator DMs you the PDF or link, send it to the bot: it becomes notes attached to that reel, and lists or roadmaps can become a daily study plan (see below) |
| `/weekend` | everything on Luma within 60 km of you this Saturday and Sunday (meetups, talks, workshops, free or paid), your topics marked 🎯; also sent every Friday at 6 pm |
| send Luma links of events you went to | saved as events you liked: their organisers are followed (new events from them, near you or online, always come through) and Groq picks new Luma events that are the same kind, with a one-line reason; `/taste` shows them, `/taste unfollow <name>` stops one |
| `/events check` `/events where online chennai` `/events near chennai` `/events topics ai, web` `/events status` | check now, change the filters, see what each site returned |
| `/me <a few lines about you>` | studies, projects, goals; used for the "For you" and "Done for you" parts |

`python eval.py --compare` runs Gemini, Groq and the local model on the same reels and writes a
side-by-side report to `data/eval/` (`--no-local` to skip the slow one, `--limit 5` for fewer reels).
`python eval.py --model gemini` (or `groq:...`, or an Ollama model) checks one engine against your ratings.

The radar reads the sites' public listing pages, which aren't official APIs and can change. If one
breaks, `/events status` shows which, and the others keep working. `EVENTS_TIME=0` / `WEEKEND_TIME=0` in `.env` turn them off; `WEEKEND_TIME=sat 08:00` moves the weekend list.

## Setup (Windows)

```powershell
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
winget install Gyan.FFmpeg; winget install Ollama.Ollama
ollama pull qwen3.5:4b
```

`.env` (never commit it):

```
BOT_TOKEN=...          # from @BotFather
OWNER_ID=...           # the bot tells you on first message
COOKIES_FILE=cookies.txt
GEMINI_API_KEY=...     # optional, main engine (free key at aistudio.google.com/apikey)
GROQ_API_KEY=...       # optional, backup engine
GEMINI_MODEL=...       # optional, comma list of Gemini models to try in order
```

`cookies.txt` comes from a spare Instagram account:
`yt-dlp --cookies-from-browser firefox --cookies cookies.txt --skip-download "<reel url>"`

Run in the background: `run_all.py` (started at login by a scheduled task), or
`start.ps1` to watch the output. `stop.ps1` / `restart.ps1` after code changes.

## PDFs and study plans

When a reel says "comment PDF", comment it yourself (💬 Open reel to comment), then send the bot what the
creator DMs you: the PDF file, or its link (PDF, Google Drive, a web page).

- It reads the whole thing (including clickable links inside the PDF), says what it is (question list,
  roadmap, course list, cheatsheet), lists every item exactly as written, and attaches it to that reel's notes.
  Links the document doesn't contain are never added.
- Lists and roadmaps can become a daily plan. It asks 2-3 questions with buttons: how many a day,
  which order (pattern by pattern, easy to hard, mixed like real interviews, as listed) and which days.
- Every study day, at the start of your free time: today's items with ✅ solved, ⏭ tomorrow, 🤔 stuck
  (a hint: approach, key idea, a pitfall; never the solution). Progress and streaks are tracked; after a few
  quiet days it offers to halve the pace or pause.
- `/study`: all plans with progress, pause or resume, today's set on demand.
- GitHub repos work too. A repo that's a folder of question CSVs per company (like
  liquidslr/leetcode-company-wise-problems) asks which company and which time period (last 30 days ... all time),
  then plans that exact list, most asked first. Other repos are read from their README. Tracking junk
  (utm_*, fbclid) is stripped from DM links.

## First impressions

- Before anyone presses Start, Telegram shows the bot's description ("What can this bot do?"), set by the bot itself.
- `/start` or `/help` (you): a setup checklist (free time, about you, events you liked) and a guide with buttons:
  what happens to a reel, planning, events, finding things, all commands.
- Anyone else who opens the bot gets one short note (per day) explaining what it is, that it's private,
  and a link to this repo. You get a one-line heads-up the first time someone new opens it.
  Set `REPO_URL` in `.env` to change the link.

## Run it 24/7 on Azure (free with Azure for Students)

The server runs the same code with `CLOUD=1`: Groq does all the AI work, no Ollama or local Whisper
(the free VM has 1 GB of RAM), videos are deleted after processing, and if Groq is down a reel waits
and is retried. Everything else (planner, reminders, events radar, Luma, buttons) works the same.

1. Create an Ubuntu 24.04 VM (size B2ats v2, 64 GB Premium SSD, SSH key login, only port 22 open).
2. From this folder on the laptop: `.\deploy\azure\send-to-server.ps1 -Ip <server ip>`
   It stops the laptop copy, installs everything on the server, copies `.env`, cookies and your data,
   and starts the `reel-agent` service.
3. On the server: `reel status`, `reel logs`, `reel update` (pull new code and restart), `reel restart`.

Files: `deploy/azure/setup.sh` (install or update, safe to re-run), `reel-agent.service` (systemd,
restarts on crash and on reboot), `reel` (shortcuts), `send-to-server.ps1` (laptop → server move).
