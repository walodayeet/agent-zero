# Task wrapper: run the LAUNCHER (which sets every A0 env var) and capture its
# output, because a scheduled-task action has no console and a crash would leave
# no trace. -Wait keeps the task's lifetime tied to the server's, so Task
# Scheduler state reflects reality.
$root = "C:\Users\dawy\a0"
Set-Location -LiteralPath $root
$psi = @{
    FilePath               = "powershell.exe"
    ArgumentList           = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $root 'run-baremetal.ps1'))
    WorkingDirectory       = $root
    RedirectStandardOutput = "C:\Users\dawy\a0-service.log"
    RedirectStandardError  = "C:\Users\dawy\a0-service.err"
    NoNewWindow            = $true
    PassThru               = $true
}
Start-Process @psi | Wait-Process
