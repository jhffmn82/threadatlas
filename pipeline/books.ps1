# Runs run.py over a folder of documents for as many days as it takes, through failures and restarts of the PC.
#   books.ps1 start <documents> <out> <calls>
#   books.ps1 stop
# `start` makes the scheduled task ThreadAtlasBooks, which runs this file with `run` and every ten minutes starts it
# again if it is gone. The task is removed by `stop`, when the store is made, and when run.py fails three times in a
# row. What run.py prints is kept in run.log in <out>.
param($do, $documents, $out, $calls, $wait = 600)
$task = 'ThreadAtlasBooks'

if ($do -eq 'start') {
    New-Item -ItemType Directory -Force $out | Out-Null
    $action = New-ScheduledTaskAction -Execute powershell.exe -Argument (
        "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" run `"$documents`" `"$out`" `"$calls`" $wait")
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 10)
    $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType S4U      # with nobody signed in
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
        -Priority 4      # a task's own default waits behind every other program for the disk
    Register-ScheduledTask $task -Action $action -Trigger $trigger -Principal $principal -Settings $settings
    Start-ScheduledTask $task
}

if ($do -eq 'stop') {
    Unregister-ScheduledTask $task -Confirm:$false
    Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe'" |
        Where-Object CommandLine -like '*books.ps1" run *' | ForEach-Object { taskkill /T /F /PID $_.ProcessId }
}

if ($do -eq 'run') {
    $env:PYTHONUTF8 = 1
    foreach ($try in 1..3) {
        cmd /c "python `"$PSScriptRoot\run.py`" `"$documents`" `"$out`" `"$calls`" >> `"$out\run.log`" 2>&1"
        if ($LASTEXITCODE -eq 0) { break }
        if ($try -lt 3) { Start-Sleep $wait }
    }
    Unregister-ScheduledTask $task -Confirm:$false
}
