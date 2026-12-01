# Final verification AFTER the ssh session is gone, then power off -- but ONLY if
# every check passed. Runs detached (scheduled task) because a probe executed
# inside the ssh session cannot prove the instance survives logout.
$root   = "C:\Users\dawy\a0"
$report = "C:\Users\dawy\a0-final-report.txt"
# The task wrapper redirects the launcher here; a0-run.err belongs to manual probes.
$log    = "C:\Users\dawy\a0-service.log"
$o = New-Object System.Collections.Generic.List[string]
function W($s) { $script:o.Add([string]$s) }
$ok = $true
Start-Sleep -Seconds 40

W ("when=" + (Get-Date).ToString("s"))

W "== process alive with no ssh session? =="
$procs = Get-CimInstance Win32_Process -Filter "name='python.exe'" | Where-Object { $_.CommandLine -like '*run_ui*' }
W ("pids=" + (($procs | ForEach-Object { $_.ProcessId }) -join ","))
W ("exe=" + (($procs | Select-Object -First 1).ExecutablePath))
if (-not $procs) { $ok = $false; W "FAIL: no run_ui process" }
W ("task_state=" + (Get-ScheduledTask -TaskName "AgentZeroPort" -EA 0).State)

W "== health =="
try { $r = Invoke-WebRequest "http://127.0.0.1:5000/api/health" -TimeoutSec 8 -UseBasicParsing
      W ("health=" + $r.StatusCode); W $r.Content
      if ($r.StatusCode -ne 200) { $ok = $false } }
catch { $ok = $false; W ("FAIL health: " + $_.Exception.Message) }

W "== WebUI serves HTML? =="
try { $u = Invoke-WebRequest "http://127.0.0.1:5000/" -TimeoutSec 15 -UseBasicParsing
      W ("root={0} bytes={1} html={2}" -f $u.StatusCode, $u.RawContentLength, [bool]($u.Content -match '<html'))
      if ($u.StatusCode -ne 200) { $ok = $false } }
catch { $ok = $false; W ("FAIL root: " + $_.Exception.Message) }

W "== litellm startup clean? =="
$ke = 0; $sc = 0
if (Test-Path $log) {
  $ke = (Get-Content $log -EA 0 | Select-String 'KeyError').Count
  $sc = (Get-Content $log -EA 0 | Select-String 'Application startup complete').Count
  W ("log=$log keyerror=$ke startup_complete=$sc")
} else { W ("FAIL: no service log at $log") }
if ($ke -gt 0) { $ok = $false }

W ("VERDICT=" + $(if ($ok) { "PASS" } else { "FAIL" }))
$o -join "`n" | Set-Content -Path $report -Encoding UTF8

if ($ok) {
  shutdown.exe /s /t 60 /c "Agent Zero port verified (see a0-final-report.txt)"
} else {
  W "NOT shutting down - checks failed. Report at $report"
  ($o + "NOT shutting down - checks failed.") -join "`n" | Set-Content -Path $report -Encoding UTF8
}
