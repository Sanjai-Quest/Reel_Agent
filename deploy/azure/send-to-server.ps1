# Moves Reel Agent from this laptop to your Azure server, in one go.
# Run from the reel-inbox folder:
#   .\deploy\azure\send-to-server.ps1 -Ip 20.xx.xx.xx
# Optional: -Key "C:\path\to\reel-agent-key.pem"  (default: Downloads\reel-agent-key.pem)
param(
    [Parameter(Mandatory = $true)][string]$Ip,
    [string]$Key = "$HOME\Downloads\reel-agent-key.pem",
    [string]$User = "azureuser"
)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent | Split-Path -Parent)
$target = "$User@$Ip"
$ssh = @("-i", $Key, "-o", "StrictHostKeyChecking=accept-new")

function Step($text) { Write-Host "`n==> $text" -ForegroundColor Cyan }

if (-not (Test-Path $Key)) { throw "Key file not found: $Key  (pass -Key with the right path)" }
if (-not (Test-Path ".env")) { throw "Run this from your reel-inbox folder (no .env here)." }

Step "Locking the key file so ssh accepts it"
icacls $Key /inheritance:r /grant:r "$($env:USERNAME):(R)" | Out-Null

Step "Stopping the laptop copy (two copies of one bot would fight over messages)"
if (Test-Path ".\stop.ps1") { & .\stop.ps1 }
try { Disable-ScheduledTask -TaskName "ReelAgent" | Out-Null; Write-Host "Laptop autostart turned off." }
catch { Write-Host "No ReelAgent scheduled task found (fine)." }

Step "Installing on the server (2-5 minutes)"
ssh @ssh $target "curl -fsSL https://raw.githubusercontent.com/Sanjai-Quest/Reel_Agent/main/deploy/azure/setup.sh | bash"

Step "Packing your notes, slots and settings (videos and logs stay here)"
$pack = Join-Path $env:TEMP "data-from-laptop.tgz"
if (Test-Path ".\data") {
    tar -czf $pack --exclude=reels --exclude=logs -C data .
} else { $pack = $null }

$cookies = "cookies.txt"
$line = Select-String -Path .env -Pattern '^COOKIES_FILE=(.+)$' | Select-Object -First 1
if ($line) { $cookies = $line.Matches[0].Groups[1].Value.Trim().Trim('"') }

Step "Copying .env, cookies and your data (encrypted, over ssh)"
$files = @(".env")
if (Test-Path $cookies) { $files += $cookies } else { Write-Host "cookies file not found at $cookies, skipping" -ForegroundColor Yellow }
if ($pack) { $files += $pack }
scp @ssh @files "${target}:reel-agent/"
if ((Test-Path $cookies) -and ((Split-Path $cookies -Leaf) -ne "cookies.txt")) {
    ssh @ssh $target "mv 'reel-agent/$(Split-Path $cookies -Leaf)' reel-agent/cookies.txt"
}
if ($pack) { Remove-Item $pack }

Step "Starting it on the server"
ssh @ssh $target "bash ~/reel-agent/deploy/azure/setup.sh"

Write-Host "`nDone. Check Telegram for 'Reel Agent is running on the server, 24/7'." -ForegroundColor Green
Write-Host "To log in to the server later:  ssh -i `"$Key`" $target"
