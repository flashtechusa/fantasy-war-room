<#
.SYNOPSIS
    Run the autonomous Auto Mode cycle on a schedule.

.DESCRIPTION
    This is the scheduler that makes Auto Mode "auto": it invokes the app's
    `python -m app.automode_cycle` entry point, which sets the optimal lineup on
    ESPN for every fully-enabled user (install switch on, account granted, user
    opted in). It is safe to run often -- with nothing enabled, or a lineup
    already optimal, it performs no ESPN write and exits in about a second.

    Only the LINEUP tier writes today; waivers and trades are planned/logged only
    (see automode_runner.py). Setting a lineup is idempotent and reversible, so a
    frequent cadence is fine.

    It runs on Sunday too, including during the games. That is the opposite of
    what this script used to do, and the change was paid for in a lost starter:
    Tee Higgins was declared inactive about ninety minutes before kickoff and
    this cycle, blacked out from 11:00, had last run at 10:07 and never saw it.

    Game-day inactives are the most valuable thing Auto Mode can catch, and they
    all land inside the window that used to be skipped. ESPN locks each player
    when HIS game starts, not when the day starts, so the late slates stay
    movable all afternoon -- and a move ESPN refuses because a player is locked
    is refused harmlessly (the cycle retries the rest one at a time).

.EXAMPLE
    # Register: check every 60 minutes (default).
    powershell -NoProfile -ExecutionPolicy Bypass -File auto-mode.ps1 -Register

    # Run one cycle now.
    powershell -NoProfile -ExecutionPolicy Bypass -File auto-mode.ps1
#>
[CmdletBinding()]
param(
    [string]$InstallDir = 'C:\FantasyWarRoom',
    [int]$Port          = 8000,
    # Register the recurring schedule instead of running a cycle now.
    [switch]$Register,
    # How often to run, in minutes. Thirty rather than sixty: the gap between an
    # inactive report and kickoff is about ninety minutes, and an hourly cadence
    # can spend most of it asleep.
    [int]$EveryMinutes = 30,
    # Kept for compatibility; the Sunday window is no longer skipped.
    [switch]$Force
)

$ErrorActionPreference = 'Continue'

$logDir = Join-Path $InstallDir 'data'
$log    = Join-Path $logDir 'auto-mode.log'

function Write-Log($Message) {
    $line = "{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Write-Host $line
    try { $line | Out-File -FilePath $log -Append -Encoding utf8 } catch { }
}

# ---------------------------------------------------------------- register --
if ($Register) {
    $self = $PSCommandPath
    if (-not $self) { $self = $MyInvocation.MyCommand.Path }

    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -WorkingDirectory $InstallDir `
        -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$self`""

    # Repeat all day; each run is cheap and idempotent, so a lineup change lands
    # within the interval instead of at the next daily tick.
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddMinutes(7) `
        -RepetitionInterval (New-TimeSpan -Minutes $EveryMinutes)

    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
        -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries `
        -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 15)

    Register-ScheduledTask -TaskName 'FantasyWarRoomAutoMode' -Action $action `
        -Trigger $trigger -Settings $settings -User 'SYSTEM' -RunLevel Highest -Force | Out-Null

    Write-Host "Registered. Running the Auto Mode cycle every $EveryMinutes minutes." -ForegroundColor Green
    Write-Host "Sundays included: inactives land ~90 minutes before kickoff."
    Write-Host "Log: $log"
    exit 0
}

# No Sunday guard. Setting a lineup is idempotent and reversible, ESPN enforces
# its own per-player locks, and the hours this used to skip are the ones that
# decide a week: inactives are announced about ninety minutes before kickoff.

New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$python = Join-Path $InstallDir '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) { Write-Log "No virtualenv at $python"; exit 1 }

# Point the app at the same database the service uses (absolute, like the
# service definition -- a relative sqlite path opens an empty database elsewhere).
$env:FWR_DATABASE_URL = "sqlite:///$($InstallDir -replace '\\','/')/data/fantasy_war_room.db"

Write-Log "=== Auto Mode cycle starting ==="
Push-Location (Join-Path $InstallDir 'backend')
try {
    & $python -m app.automode_cycle 2>&1 | ForEach-Object { Write-Log $_ }
    $code = $LASTEXITCODE
} finally {
    Pop-Location
}
Write-Log "=== Auto Mode cycle finished (exit $code) ==="
exit $code
