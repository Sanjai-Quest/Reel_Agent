#!/usr/bin/env bash
# Sets up (or updates) Reel Agent on a fresh Ubuntu server. Safe to run again any time.
#
#   First time, on the server:
#     curl -fsSL https://raw.githubusercontent.com/Sanjai-Quest/Reel_Agent/main/deploy/azure/setup.sh | bash
#   Then copy .env and cookies.txt from your laptop (send-to-server.ps1 does it) and run it once more.
set -euo pipefail

REPO=https://github.com/Sanjai-Quest/Reel_Agent.git
APP="$HOME/reel-agent"
ME="$(whoami)"

say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }

say "System packages (python, ffmpeg, git)"
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
  python3 python3-venv python3-pip ffmpeg git libgl1 libglib2.0-0 >/dev/null

say "Clock set to India time (your slots and reminders use it)"
sudo timedatectl set-timezone Asia/Kolkata

if [ ! -f /swapfile ]; then
  say "2 GB swap file (the server has only 1 GB of RAM)"
  sudo fallocate -l 2G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile >/dev/null
  sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  echo 'vm.swappiness=20' | sudo tee /etc/sysctl.d/99-reel.conf >/dev/null
  sudo sysctl -q -p /etc/sysctl.d/99-reel.conf
fi

if [ -d "$APP/.git" ]; then
  say "Updating the code"
  git -C "$APP" pull -q --ff-only
else
  say "Downloading the code"
  git clone -q "$REPO" "$APP"
fi

say "Python packages (takes 2-4 minutes the first time)"
cd "$APP"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements-cloud.txt

say "Background service and the 'reel' command"
sed "s#__USER__#$ME#g; s#__APP__#$APP#g" deploy/azure/reel-agent.service | sudo tee /etc/systemd/system/reel-agent.service >/dev/null
sudo install -m 755 deploy/azure/reel /usr/local/bin/reel
sudo systemctl daemon-reload

# a laptop data backup sent by send-to-server.ps1
if [ -f "$APP/data-from-laptop.tgz" ]; then
  say "Restoring your saved notes, slots and settings from the laptop"
  mkdir -p data
  tar -xzf data-from-laptop.tgz -C data
  rm -f data-from-laptop.tgz
fi

if [ ! -f "$APP/.env" ]; then
  say "Almost done"
  echo "No .env yet. From your laptop, run deploy\\azure\\send-to-server.ps1 (it copies .env and cookies.txt),"
  echo "or create it here with:  nano $APP/.env"
  exit 0
fi

say "Adjusting .env for the server"
# Windows paths and laptop-only settings don't apply here
sed -i -E '/^(COOKIES_FILE|CLOUD|LOCAL_MODEL|WHISPER_DEVICE|WHISPER_SIZE|CPU_SHARE|OLLAMA_URL)=/d' .env
sed -i 's/\r$//' .env
{ echo "COOKIES_FILE=cookies.txt"; echo "CLOUD=1"; } >> .env
chmod 600 .env
[ -f cookies.txt ] && chmod 600 cookies.txt || echo "Note: no cookies.txt yet, so Instagram downloads may fail until you copy it."

say "Starting Reel Agent"
sudo systemctl enable -q reel-agent
sudo systemctl restart reel-agent
sleep 8
if systemctl is-active -q reel-agent; then
  echo "Running. You should get 'Reel Agent is running on the server, 24/7' in Telegram."
  echo "Useful:  reel status | reel logs | reel update | reel restart"
else
  echo "It didn't start. Showing the last lines of the log:"
  sudo journalctl -u reel-agent -n 30 --no-pager
fi
