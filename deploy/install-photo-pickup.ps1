# Run once on Nick's computer: every 10 minutes, file the served photos waiting on the Pi
# into Desktop\returns (collect_photos.py). Runs while he is signed in; no window appears.
# Running it again replaces the task. To remove it:
#   Unregister-ScheduledTask -TaskName "ServeCT served photos"
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $python)) { throw "Not found: $python. Make the .venv first (see README)." }

$action = New-ScheduledTaskAction -Execute $python -Argument "collect_photos.py" -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 10)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
Register-ScheduledTask -TaskName "ServeCT served photos" -Action $action -Trigger $trigger -Settings $settings `
    -Description "Files the photos sent to the Dispatch bot into Desktop\returns, by job number." -Force | Out-Null
Write-Output "Installed: ServeCT served photos, every 10 minutes."
