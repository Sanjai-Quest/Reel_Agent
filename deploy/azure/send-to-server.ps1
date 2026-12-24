# Moves Reel Agent from this laptop to your Azure server, in one go.
# Run from the reel-inbox folder:
#   .\deploy\azure\send-to-server.ps1 -Ip 20.xx.xx.xx
# Optional: -Key "C:\path\to\reel-agent-key.pem"  (default: Downloads\reel-agent-key.pem)
param(
    [Parameter(Mandatory = $true)][string]$Ip,
    [string]$Key = "",
    [string]$User = "azureuser"
)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent | Split-Path -Parent)
$target = "$User@$Ip"

function Step($text) { Write-Host "`n==> $text" -ForegroundColor Cyan }
function Check($what) {
    if ($LASTEXITCODE -ne 0) {
        Write-Host "`nStopped: $what failed (exit code $LASTEXITCODE). Nothing after this step was done." -ForegroundColor Red
        Write-Host "Your laptop copy is stopped. To run it on the laptop again:  .\restart.ps1; Enable-ScheduledTask ReelAgent" -ForegroundColor Yellow
        exit 1
    }
}

if (-not (Test-Path ".env")) { throw "Run this from your reel-inbox folder (no .env here)." }

# The key lives in .ssh, readable only by you (ssh refuses keys other accounts can read)
$safeKey = Join-Path $HOME ".ssh\reel-agent_key.pem"
if (-not $Key) {
    $Key = @($safeKey, "$HOME\Downloads\reel-agent_key.pem", "$HOME\Downloads\reel-agent-key.pem") |
        Where-Object { Test-Path $_ } | Select-Object -First 1
}
if (-not $Key -or -not (Test-Path $Key)) { throw "Key file not found. Pass it with -Key `"C:\path\to\reel-agent_key.pem`"" }

Step "Locking the key file so ssh accepts it"
New-Item -ItemType Directory -Force (Split-Path $safeKey) | Out-Null
$src = (Resolve-Path $Key).Path
if ($src -ne $safeKey) {
    $content = [System.IO.File]::ReadAllBytes($src)
    if (Test-Path $safeKey) {
        icacls $safeKey /grant:r "$($env:USERNAME):F" | Out-Null   # make sure we may replace the old key
        Remove-Item $safeKey -Force
    }
    [System.IO.File]::WriteAllBytes($safeKey, $content)
}
$Key = $safeKey
$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
# no admin needed: drop inherited permissions, give only you access, then remove anyone else still listed
icacls $Key /inheritance:r | Out-Null
icacls $Key /grant:r "${me}:F" | Out-Null
foreach ($rule in (Get-Acl $Key).Access) {
    $who = $rule.IdentityReference.Value
    if ($who -ne $me) { icacls $Key /remove:g "$who" | Out-Null; icacls $Key /remove:d "$who" | Out-Null }
}
$left = ((Get-Acl $Key).Access | ForEach-Object { $_.IdentityReference.Value }) -join ", "
Write-Host "Key saved at $Key (access: $left)."
$ssh = @("-i", $Key, "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=20")

Step "Testing the connection"
ssh @ssh $target "echo connected"
Check "Connecting to the server"


Step "Stopping the laptop copy (two copies of one bot would fight over messages)"
if (Test-Path ".\stop.ps1") { & .\stop.ps1 }
# -ErrorAction Stop matters: without it a refused change (task made with admin rights) printed "turned off" anyway
if (Get-ScheduledTask -TaskName "ReelAgent" -ErrorAction SilentlyContinue) {
    try { Unregister-ScheduledTask -TaskName "ReelAgent" -Confirm:$false -ErrorAction Stop; Write-Host "Laptop autostart removed." }
    catch { Write-Host "Couldn't remove the ReelAgent startup task. Run PowerShell as Administrator and run: Unregister-ScheduledTask -TaskName ReelAgent -Confirm:`$false" -ForegroundColor Yellow }
} else { Write-Host "No ReelAgent startup task on this laptop (fine)." }

Step "Installing on the server (2-5 minutes)"
ssh @ssh $target "curl -fsSL https://raw.githubusercontent.com/Sanjai-Quest/Reel_Agent/main/deploy/azure/setup.sh | bash"
Check "Installing on the server"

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
Check "Copying files"
if ((Test-Path $cookies) -and ((Split-Path $cookies -Leaf) -ne "cookies.txt")) {
    ssh @ssh $target "mv 'reel-agent/$(Split-Path $cookies -Leaf)' reel-agent/cookies.txt"
}
if ($pack) { Remove-Item $pack }

Step "Starting it on the server"
ssh @ssh $target "bash ~/reel-agent/deploy/azure/setup.sh"
Check "Starting on the server"

Write-Host "`nDone. Check Telegram for 'Reel Agent is running on the server, 24/7'." -ForegroundColor Green
Write-Host "To log in to the server later:  ssh -i `"$Key`" $target"
