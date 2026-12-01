# Re-point the A0 autostart task at the launcher. Paste as ONE block.
# Why: the launcher (run-baremetal.ps1) sets A0_PRELOAD_LLM_SYNC, KMP_DUPLICATE_LIB_OK,
# A0_LOCAL_RUNTIME, PATH and the playwright dir. A task that calls run_ui.py directly
# skips all of them and dies with litellm's KeyError at logon.
$root = "C:\Users\dawy\a0"

# Stop any stale instance first: run-baremetal.ps1 uses Stop error-action and
# aborts if :5000 is already held.
Get-CimInstance Win32_Process -Filter "name='python.exe'" |
  Where-Object { $_.CommandLine -like '*run_ui*' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

$a = New-ScheduledTaskAction -Execute "powershell.exe" -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File',"$root\run-baremetal.ps1" -WorkingDirectory $root
Register-ScheduledTask -TaskName "AgentZeroPort" -Force -Action $a -Trigger (New-ScheduledTaskTrigger -AtLogOn) -Principal (New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$env:USERNAME" -LogonType Interactive -RunLevel Highest) -Settings (New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero))

# Prove what actually got registered:
(Get-ScheduledTask AgentZeroPort).Actions | Format-List Execute,Arguments,WorkingDirectory
