# Installs aanya's agent on a Windows machine and connects it.
#   iex "& { $(irm __SERVER__/device/install.ps1) } -Code <join-code> -Name <name> [-Desktop]"
# Without -Desktop the agent runs as a background service task: commands and
# files only. With -Desktop the machine is set to sign in automatically and the
# agent starts inside that desktop session, so programs it opens are visible
# and it can take screenshots and click. Run as Administrator.
param(
  [Parameter(Mandatory = $true)][string]$Code,
  [string]$Name = $env:COMPUTERNAME,
  [switch]$Desktop
)
$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$Server = '__SERVER__'
$Dir = Join-Path $env:ProgramData 'aanya-agent'
$PyDir = Join-Path $Dir 'python'
New-Item -ItemType Directory -Force -Path $Dir | Out-Null

$py = Join-Path $PyDir 'python.exe'
if (-not (Test-Path $py)) {
  $zip = Join-Path $Dir 'python.zip'
  Invoke-WebRequest -UseBasicParsing 'https://www.python.org/ftp/python/3.12.7/python-3.12.7-embed-amd64.zip' -OutFile $zip
  Expand-Archive -Force $zip $PyDir
  Remove-Item $zip
}
Invoke-WebRequest -UseBasicParsing "$Server/device/agent.py" -OutFile (Join-Path $Dir 'aanya_agent.py')
Invoke-WebRequest -UseBasicParsing "$Server/device/aanya-win-helper.ps1" -OutFile (Join-Path $Dir 'aanya-win-helper.ps1')

$env:AANYA_AGENT_DIR = $Dir
& $py (Join-Path $Dir 'aanya_agent.py') join --server $Server --code $Code --name $Name
if ($LASTEXITCODE -ne 0) { throw 'joining aanya failed' }
[Environment]::SetEnvironmentVariable('AANYA_AGENT_DIR', $Dir, 'Machine')

$action = New-ScheduledTaskAction -Execute $py -Argument ('"' + (Join-Path $Dir 'aanya_agent.py') + '" run') -WorkingDirectory $Dir
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
Unregister-ScheduledTask -TaskName 'aanya-agent' -Confirm:$false -ErrorAction SilentlyContinue

if ($Desktop) {
  # Sign the machine in automatically so there is a desktop to work in.
  $user = 'Administrator'
  $chars = (48..57) + (65..90) + (97..122)
  $pw = -join ($chars | Get-Random -Count 20 | ForEach-Object { [char]$_ }) + 'aA1!'
  net user $user $pw | Out-Null
  $wl = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
  Set-ItemProperty $wl AutoAdminLogon '1'
  Set-ItemProperty $wl DefaultUserName $user
  Set-ItemProperty $wl DefaultPassword $pw
  $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
  $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest
  Register-ScheduledTask -TaskName 'aanya-agent' -Action $action -Trigger $trigger -Principal $principal -Settings $settings | Out-Null
  Write-Output "aanya agent installed as '$Name'. Restarting once so the desktop session starts."
  shutdown /r /t 5
} else {
  $trigger = New-ScheduledTaskTrigger -AtStartup
  $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
  Register-ScheduledTask -TaskName 'aanya-agent' -Action $action -Trigger $trigger -Principal $principal -Settings $settings | Out-Null
  Start-ScheduledTask -TaskName 'aanya-agent'
  Write-Output "aanya agent installed and started as '$Name'."
}
