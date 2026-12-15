# Register the current user's simulation-only worker after bootstrap.
[CmdletBinding(SupportsShouldProcess=$true)]
param()
$ErrorActionPreference = 'Stop'
$name = 'EVCS-DailyReport-Sender'
$worker = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\worker')).Path
$script = (Resolve-Path -LiteralPath (Join-Path $worker 'daily_worker.py')).Path
if ($env:EVCS_DAILY_HOME) { throw 'Use the default state directory for this installer.' }
if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    throw 'A worker task already exists. Do not duplicate a running installation.'
}
$python = (Get-Command python.exe -CommandType Application).Source
$exe = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
if (!(Test-Path -LiteralPath $exe -PathType Leaf)) {throw 'Python 3.11+ with pythonw is required'}
Push-Location -LiteralPath $worker
try {
    & $python -B -E -s -c "import sys,local_settings as s;sys.exit(0 if sys.version_info >= (3,11) and s.unseal('worker.dpapi').get('live') is False and s.unseal('wechat.dpapi').get('allow_daily_reports') is False else 1)"
    if ($LASTEXITCODE -ne 0) {throw 'Set up disabled credentials first'}
} finally {Pop-Location}
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $exe -Argument ('-B -E -s -X utf8 "' + $script + '"') -WorkingDirectory $worker
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$logon = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Seconds 120)
if ($PSCmdlet.ShouldProcess($name, 'Register a one-minute poll task')) {
    Register-ScheduledTask -TaskName $name -Action $action -Trigger @($trigger,$logon) -Principal $principal -Settings $settings
}
