# Ensure the bare-metal Agent Zero server is listening.
# Intended for the AgentZeroPerf scheduled task (every 5 minutes): starts the
# server only when the port is free, so a manual stop is honoured while it runs.
# The server itself runs under the AgentZeroServer task so Task Scheduler keeps
# its process tree alive after this watchdog action exits.
#
# Diagnostics go through Write-Warning, not Write-Error: with
# ErrorActionPreference=Stop a Write-Error becomes terminating and the explicit
# exit codes below stop being what Task Scheduler reports as the result.
#
# Exit codes: 0 = running or started, 1 = the server task is missing,
# 2 = schtasks could not start it, 3 = A0_PORT is not a number.
$ErrorActionPreference = "Stop"

$rawPort = if ($env:A0_PORT) { $env:A0_PORT } else { "5000" }
$port = 0
if (-not [int]::TryParse($rawPort, [ref]$port)) {
    Write-Warning "A0_PORT='$rawPort' is not a port number."
    exit 3
}

# Get-NetTCPConnection exists on Windows 8/Server 2012 and later; Windows 7 and
# Server 2008 R2 need netstat. Falling back keeps the probe from returning
# nothing at all on those hosts, which would look like "port free".
$busy = $null
if (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue) {
    $busy = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
} else {
    $line = & netstat.exe -ano -p TCP | Select-String -Pattern "LISTENING" |
        Where-Object { $_.Line -match "[:.]$port\s" } | Select-Object -First 1
    if ($line) { $busy = $line }
}
if ($busy) { exit 0 }

$taskName = "AgentZeroServer"
& schtasks.exe /query /tn $taskName *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Warning "Port $port is free and scheduled task '$taskName' does not exist. Run install-baremetal.ps1 -RegisterTasks."
    exit 1
}

& schtasks.exe /run /tn $taskName | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Warning "schtasks /run /tn $taskName failed with exit $LASTEXITCODE."
    exit 2
}
exit 0
