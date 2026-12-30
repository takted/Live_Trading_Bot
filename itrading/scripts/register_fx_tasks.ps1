<#
.SYNOPSIS
  Create or update the ten per-pair FX bot tasks in Windows Task Scheduler.

.DESCRIPTION
  Each task runs itrading.scripts.run_fx_pair five minutes before the pair's entry window
  (read from parameters_live_<pair>.json). Triggers are fixed in UTC, so they follow the
  UTC entry windows across DST. Logs: logs\<PAIR>_YYYYMMDD.log.

  Do not run start_10_forex.bat / run_bot_forex.bat alongside these tasks.
  Re-run this script after changing an entry window.

.EXAMPLE
  .\itrading\scripts\register_fx_tasks.ps1 -DryRun
#>
[CmdletBinding()]
param([switch]$DryRun)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$python = Join-Path $root '.venv\Scripts\pythonw.exe'   # no console window to close by accident
$taskPath = '\ITrading\'
$clientIds = [ordered]@{
    AUDUSD = 101; EURGBP = 102; EURJPY = 103; EURUSD = 104; GBPJPY = 105
    GBPUSD = 106; NZDUSD = 107; USDCAD = 108; USDCHF = 109; USDJPY = 110
}
if (-not (Test-Path $python)) { throw "Python not found: $python" }

$eastern = [TimeZoneInfo]::FindSystemTimeZoneById('Eastern Standard Time')
$nowUtc = [DateTime]::UtcNow

# Validate every pair before touching Task Scheduler.
$tasks = foreach ($pair in $clientIds.Keys) {
    $config = Join-Path $root "itrading\config\parameters_live_$($pair.ToLower()).json"
    $params = (Get-Content $config -Raw | ConvertFrom-Json).STRATEGY_PARAMS
    if (-not $params.use_time_range_filter) { throw "${pair}: use_time_range_filter is off in $config" }

    $minutes = (([int]$params.entry_start_hour * 60) + [int]$params.entry_start_minute - 5 + 1440) % 1440
    $start = $nowUtc.Date.AddMinutes($minutes)
    if ($start -le $nowUtc) { $start = $start.AddDays(1) }

    foreach ($date in '2026-01-05', '2026-07-06') {
        $local = [TimeZoneInfo]::ConvertTimeFromUtc(
            [DateTime]::SpecifyKind(([DateTime]$date).Date.AddMinutes($minutes), 'Utc'), $eastern)
        $localMinutes = [int]$local.TimeOfDay.TotalMinutes
        if ($localMinutes -ge (17 * 60 + 12) -and $localMinutes -le (17 * 60 + 18)) {
            throw "${pair}: start $($local.ToString('HH:mm')) ET falls in the 17:12-17:18 restart window"
        }
    }

    # These UTC and ET start times share a calendar day, so the weekdays are unambiguous.
    $days = if ($minutes -ge 21 * 60) { 'Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday' }
            else { 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday' }

    [pscustomobject]@{
        Name      = "FX $pair"
        Pair      = $pair
        ClientId  = $clientIds[$pair]
        Boundary  = $start.ToString("yyyy-MM-dd'T'HH:mm:ss'Z'")
        StartUtc  = $start.ToString('HH:mm')
        WinterEt  = [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::SpecifyKind(([DateTime]'2026-01-05').AddMinutes($minutes), 'Utc'), $eastern).ToString('HH:mm')
        SummerEt  = [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::SpecifyKind(([DateTime]'2026-07-06').AddMinutes($minutes), 'Utc'), $eastern).ToString('HH:mm')
        Days      = $days
        Arguments = "-m itrading.scripts.run_fx_pair --pair $pair --client-id $($clientIds[$pair])"
    }
}

if ($DryRun) {
    foreach ($task in $tasks) {
        Write-Output ("{0}{1}`n  run:      {2} {3}`n  cwd:      {4}`n  trigger:  {5} UTC (ET winter {6} / summer {7}), {8}, first {9}" -f
            $taskPath, $task.Name, $python, $task.Arguments, $root, $task.StartUtc, $task.WinterEt,
            $task.SummerEt, ($task.Days -join ','), $task.Boundary)
        Write-Output "  settings: IgnoreNew, start on AC power only, keep running on battery, no wake, 24h limit"
        Write-Output "  log:      $root\logs\$($task.Pair)_YYYYMMDD.log"
    }
    Write-Output "DryRun: $($tasks.Count) task definitions; nothing registered."
    return
}

$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 24)

foreach ($task in $tasks) {
    $action = New-ScheduledTaskAction -Execute $python -Argument $task.Arguments -WorkingDirectory $root
    $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $task.Days -At $task.StartUtc
    $trigger.StartBoundary = $task.Boundary
    Register-ScheduledTask -TaskPath $taskPath -TaskName $task.Name -Action $action -Trigger $trigger `
        -Settings $settings -Force | Out-Null
    $next = (Get-ScheduledTaskInfo -TaskPath $taskPath -TaskName $task.Name).NextRunTime
    Write-Output "Registered $($task.Name) (clientId $($task.ClientId)); next run $next"
}
