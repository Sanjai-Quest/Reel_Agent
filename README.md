# Reel Agent

I save a lot of Instagram reels and almost never go back to them. Reel Agent fixes that. You share a reel to a Telegram bot, and a minute later you get notes good enough that you never need to rewatch it. Then it puts the reel into your free time, reminds you, and does the boring parts for you where it can.

It runs 24/7 on a small Azure server (free with Azure for Students) and talks to you through Telegram.

## What it does

Share a reel (Instagram, Share, Telegram, the bot). The bot downloads it, reads the text on screen, transcribes the audio and writes:

- the idea, taught step by step
- every fact, tool, link, step and piece of code from the reel
- why it works (extra context, labelled as not from the reel)
- what it means for you, based on a few lines you tell it with `/me`
- a draft, template, checklist or starter code it writes for you
- a short quiz, and links to reels you saved earlier on the same topic

Each reel also gets a kind (17 kinds, such as tool, course, job post, hackathon and career advice), an urgency, and a deadline if the reel mentions one.

It then plans reels into the free time you give it (`/slots weekdays 8:30pm-9:30pm, sat-sun 5pm-7pm`). Deadlines go first, then urgency, then the oldest. You get a plan at 8 am and a reminder when each slot starts, with Done, Later and Skip buttons.

Other things it handles:

- "Comment PDF to get it" reels. It spots the keyword and gives you a button to open the reel and comment. When the creator DMs you the PDF or a link (a PDF, Google Drive, a GitHub repo or a web page), you send it to the bot. It reads it, attaches it to the reel, and can turn lists and roadmaps into a daily study plan. It asks how many a day, in what order and on which days, then sends today's questions with solved, tomorrow and stuck buttons. Stuck gives a hint, never the answer.
- Company-wise LeetCode repos. A repo like liquidslr/leetcode-company-wise-problems (470 company folders) makes the bot ask which company and which time period, then plans that exact list, most asked first.
- Hackathons and events. Every morning it checks Devpost, Unstop, Devfolio and Luma for events that fit you (online or near your city, your topics). Send it Luma links of events you went to and it follows those organisers and picks similar events, with a one-line reason for each. On Friday evening it sends what's on near you that weekend.
- Starred events get a registration kit (bio, why you want to join, idea pitches, team names, tap to copy), a calendar file, and a nudge the evening before and the morning they close if you haven't marked them done.
- A calendar file for any deadline, a Jupyter notebook from a coding reel, and a domain age and HTTPS check for sites a reel names.

It never submits, registers or pays for you. It drafts, plans and reminds. You press the final button.

## How it works

```mermaid
flowchart LR
    A[Instagram reel] -->|Share| B[Telegram bot]
    B -->|yt-dlp| C[Video]
    C --> D[Text on screen<br/>RapidOCR]
    C --> E[Audio transcript<br/>Whisper on Groq]
    D --> F[Notes<br/>gpt-oss-120b on Groq<br/>or Gemini]
    E --> F
    F --> G[Code checks]
    G --> H[Result card + Full notes]
    H --> I[Planner + reminders]
    J[Devpost, Unstop,<br/>Devfolio, Luma] --> K[Events radar] --> I
    L[PDF / GitHub link<br/>from a DM] --> M[Study plans] --> I
```

The model's answer is checked in code before you see it, because a confident wrong deadline is worse than none:

- a deadline is kept only if its exact words appear in the reel
- links and domains must appear in the reel, and made-up ones are marked [unverified link]
- listed items and code must match what the reel shows
- urgency is worked out from the deadline, not guessed
- links in study plans come from the document itself, never generated

The worker keeps reels on their own loop, separate from reminders and the events radar, so a slow website never holds up a reel.

## Engines

Groq (gpt-oss-120b, with Whisper for audio) is the default. Gemini can watch the video directly and is useful for reels with little text, but it's slower (20 to 75 seconds a reel in my tests against 2 to 3 seconds for Groq). On a laptop there's also an offline fallback, Qwen3.5 4B through Ollama. On my test reels Groq got the kind right on 4 of 5 and the local model on 2 of 5, and the local model took about 4 minutes a reel on my laptop.

`python eval.py --compare` runs the engines on the same reels and writes a side-by-side report to `data/eval/`.

## Commands

| In Telegram | What happens |
|---|---|
| share or paste a reel link | notes, kind, urgency, a planned slot |
| paste a PDF, GitHub or other link | notes, attached to the reel that asked for it, and a study plan if it's a list |
| type any words | search everything you've saved |
| `/today` `/week` | your plan |
| `/slots` | your free time |
| `/study` | study plans, progress and streaks |
| `/events` `/weekend` | hackathons and events for you, and this weekend near you |
| `/plans` | events you starred and when they're planned |
| `/taste` | events you liked and organisers you follow |
| `/recent` `/kinds` `/find` | browse your library |
| `/stats` | how often the kind was right, and how fast it is |
| `/me` | a few lines about you |
| `/help` | setup checklist and guide |

The bot belongs to one owner, but anyone can try it. In open mode (the default), whoever opens the bot becomes a guest and can share reels and get notes in their own chat. Trying it is kept small, because the spare Instagram account, Groq's free tier and the 1 GiB server are shared:

- 1 reel a day per person, 3 in total, up to 90 seconds and 40 MB (checked before downloading)
- 2 download tries a day per person, failed ones included, and 8 downloads a day for all guests together; after that it says "busy today"
- one guest reel at a time, and the owner's reels always go first
- more than 5 messages a minute are ignored, and more than 20 in 10 minutes mutes that chat for a day

A guest's result card has 📖 Full notes, 👍 Right kind / 👎 Wrong kind, and 📅 Add to calendar when the reel has a deadline or event date. The calendar button sends an .ics file, so the reminder lives in the guest's own phone calendar and the bot keeps no schedule for them. Guest ratings go to `data/guest_labels.jsonl`, apart from the owner's, and `/stats` shows guest accuracy on its own line.

Guests' reels never go into the owner's library or plan, and their notes aren't written from the owner's profile. `/guests` shows who's trying it and blocks anyone. `/guests approval` switches back to approval mode, where visitors get a short note and the owner gets a button to let each person in (people let in that way get 10 reels a day). `/guests open` turns open mode back on. All the limits can be changed in `.env`.

## Stack

Python, python-telegram-bot, yt-dlp, ffmpeg, RapidOCR, faster-whisper, Groq API, Gemini API, Ollama, pypdf, systemd on an Azure Ubuntu VM.

## Run your own

You need a Telegram bot token from @BotFather, a free Groq API key (console.groq.com/keys), and cookies from a spare Instagram account (not your main one) so yt-dlp can download reels.

On Windows:

```powershell
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
winget install Gyan.FFmpeg
```

Create `.env` (never commit it):

```
BOT_TOKEN=...          # from @BotFather
OWNER_ID=...           # message the bot once and it tells you
GROQ_API_KEY=...
COOKIES_FILE=cookies.txt
GEMINI_API_KEY=...     # optional
PRIMARY=groq           # or gemini
```

Get the cookies with `yt-dlp --cookies-from-browser firefox --cookies cookies.txt --skip-download "<any reel url>"` while logged in to the spare account in Firefox. Then run `python run_all.py`. It starts the bot and the worker and restarts them if they crash.

### On Azure, 24/7

1. With Azure for Students, create an Ubuntu 24.04 VM, size B2ats v2, 64 GiB Premium SSD, SSH key login, port 22 only. Student accounts can only use a few regions (Cloud Shell: `az policy assignment list --disable-scope-strict-match`), and Groq and Gemini refuse requests from Hong Kong, so avoid East Asia.
2. From the project folder on Windows: `.\deploy\azure\send-to-server.ps1 -Ip <server ip> -Key <path to .pem>`. It installs everything, copies `.env`, the cookies and your data, sets the clock to India time (change it in setup.sh) and starts the service.
3. On the server: `reel status`, `reel logs`, `reel update` (pull new code and restart), `reel restart`.

On the server the worker runs with `CLOUD=1`: no local models (the VM has 1 GB of RAM), videos are deleted after processing, and a reel waits and retries if Groq is busy.

## Limits

- Instagram can block the spare account if it downloads too much. Use one you don't mind losing. The open-mode limits above are there to keep guests from causing that.
- The events radar reads public listing pages, not official APIs, so a site can change and break its part. `/events status` shows which one.
- Groq's free tier has per-minute limits. The worker waits and retries when it hits them.
- Scanned PDFs have no text to read, and very long PDFs are read up to about 25 pages.
