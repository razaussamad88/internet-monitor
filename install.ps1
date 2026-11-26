#Requires -RunAsAdministrator
# Registers two scheduled tasks:
#   InternetMonitor-Service  - at system startup, as SYSTEM (runs even when nobody is logged in)
#   InternetMonitor-Notifier - at logon of any user, in that user's session (shows the toasts)
param(
    [string]$Python = (Get-Command pythonw.exe -ErrorAction Stop).Source,
    [ValidateRange(1, 3600)][int]$IntervalSeconds = 5,  # how often connectivity is checked
    [ValidateRange(1, 100)][int]$Failures = 3,          # consecutive failed checks before "down"
    [ValidateRange(0, 3600)][int]$ReminderSeconds = 5   # repeat the notification this often while down (0 = off)
)

$ErrorActionPreference = 'Stop'
$script = Join-Path $PSScriptRoot 'internet_monitor.py'
if ($Python -like '*\WindowsApps\*') {
    throw "The Microsoft Store Python ($Python) can't be run by SYSTEM. Install Python from python.org (for all users) and re-run, or pass -Python <path to pythonw.exe>."
}
if ($Python -like "$env:LOCALAPPDATA*" -or $Python -like "$env:USERPROFILE*") {
    Write-Warning "Python is under a user profile; SYSTEM may not be able to run it. Pass -Python <path to a system-wide pythonw.exe> if the service doesn't start."
}
if ($PSScriptRoot -like "$env:USERPROFILE*") {
    Write-Warning "This folder is inside a user profile; SYSTEM may not be able to read it. Consider moving the project to e.g. C:\InternetMonitor."
}

$probeTimeout = [Math]::Max(1, [Math]::Min(3, $IntervalSeconds - 1))

# Re-running replaces the tasks; stop old instances first so they don't run twice.
foreach ($name in 'InternetMonitor-Service', 'InternetMonitor-Notifier') {
    Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
}

$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)

$service = @{
    TaskName  = 'InternetMonitor-Service'
    Action    = New-ScheduledTaskAction -Execute $Python -Argument "`"$script`" monitor --interval $IntervalSeconds --failures $Failures --timeout $probeTimeout" -WorkingDirectory $PSScriptRoot
    Trigger   = New-ScheduledTaskTrigger -AtStartup
    Principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    Settings  = $settings
    Force     = $true
}
Register-ScheduledTask @service | Out-Null

$notifier = @{
    TaskName  = 'InternetMonitor-Notifier'
    Action    = New-ScheduledTaskAction -Execute $Python -Argument "`"$script`" notify --remind $ReminderSeconds" -WorkingDirectory $PSScriptRoot
    Trigger   = New-ScheduledTaskTrigger -AtLogOn
    Principal = New-ScheduledTaskPrincipal -GroupId 'BUILTIN\Users' -RunLevel Limited
    Settings  = $settings
    Force     = $true
}
Register-ScheduledTask @notifier | Out-Null

Start-ScheduledTask -TaskName 'InternetMonitor-Service'
Start-ScheduledTask -TaskName 'InternetMonitor-Notifier'
Write-Host "Installed. Service and notifier started now, checking every $IntervalSeconds s (down after $Failures failed checks). Both start automatically at boot/logon."
