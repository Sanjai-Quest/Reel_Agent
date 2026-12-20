# Reel Agent

A personal agent for saved Instagram reels. Share a reel to a Telegram bot and it
turns it into a lesson good enough that you don't need to rewatch it:

- **the idea**, taught step by step (examples rebuilt, not squashed into a line)
- **facts, every listed item, steps and code** pulled from the audio and the text on screen
- **why it works** (added context, clearly labelled as not from the reel)
- **for you**: applied to your own projects and goals (`/me` tells it who you are)
- **done for you**: a draft, template, checklist or starter code it writes for you
- **related reels** you saved before, and a **quiz** so it sticks

Runs on a laptop. Uses Groq when online and a local model (Qwen3.5 4B via Ollama)
when offline.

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
| `/me <a few lines about you>` | studies, projects, goals; used for the "For you" and "Done for you" parts |

`python eval.py` re-runs every rated reel and reports accuracy. Run it after any change
to the prompt or model; `--model groq:openai/gpt-oss-120b` or `--model gemma4:e4b` to compare.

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
GROQ_API_KEY=...       # optional; without it everything runs locally
```

`cookies.txt` comes from a spare Instagram account:
`yt-dlp --cookies-from-browser firefox --cookies cookies.txt --skip-download "<reel url>"`

Run in the background: `run_all.py` (started at login by a scheduled task), or
`start.ps1` to watch the output. `stop.ps1` / `restart.ps1` after code changes.
