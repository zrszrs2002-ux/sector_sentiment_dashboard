param(
    [string]$TaskName = "SectorSentimentRSSCollector",
    [string]$PythonExe,
    [switch]$ReplaceExisting
)

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $PythonExe) { $PythonExe = Join-Path $ProjectRoot ".venv\Scripts\pythonw.exe" }
$PythonExe = (Get-Command $PythonExe -CommandType Application -ErrorAction Stop).Source
$Existing = Get-ScheduledTask -TaskName $TaskName -TaskPath "\" -ErrorAction SilentlyContinue
if ($Existing -and -not $ReplaceExisting) {
    throw "Task already exists. Inspect it before using -ReplaceExisting."
}

# Local scans only: no paid brief regeneration, no secrets in task arguments.
$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument "-X utf8 -m src.daily_run" -WorkingDirectory $ProjectRoot
$Triggers = foreach ($StartTime in @("06:00", "12:00", "18:00", "23:00")) {
    New-ScheduledTaskTrigger -Daily -At $StartTime
}
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 45) `
    -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 15)
$User = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$Principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Triggers -Settings $Settings `
    -Principal $Principal -Description "Local financial RSS scan, FinBERT replay and shadow evaluation. No LLM API calls." `
    -Force:$ReplaceExisting | Out-Null
Get-ScheduledTaskInfo -TaskName $TaskName | Select-Object TaskName, NextRunTime, LastTaskResult
