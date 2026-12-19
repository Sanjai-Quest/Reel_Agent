& "$PSScriptRoot\stop.ps1"
Start-Sleep 2
Start-ScheduledTask -TaskName "ReelAgent"
"Reel Agent restarted."
