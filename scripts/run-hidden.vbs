' Run a PowerShell script with no visible console window.
'
'   wscript.exe run-hidden.vbs "<absolute script path>"
'
' Task Scheduler runs an "interactive" action in the user session, so a plain
' powershell.exe action flashes a console window (the watchdog did this every
' five minutes). Window style 0 creates the console hidden and the server
' process inherits it.
'
' The script is started WAIT=TRUE on purpose: if the action returns immediately,
' Task Scheduler can tear down the action's process tree and the server dies
' with it. Waiting keeps the task "Running" for the lifetime of the server,
' which is what keeps its process tree alive.
'
' powershell.exe is addressed by absolute path so the task does not depend on
' the PATH the scheduler inherits at logon.
Option Explicit
Dim sh, script, ps, cmd, code
If WScript.Arguments.Count < 1 Then
    WScript.Quit 1
End If
script = WScript.Arguments(0)
Set sh = CreateObject("WScript.Shell")
ps = sh.ExpandEnvironmentStrings("%SystemRoot%") & "\System32\WindowsPowerShell\v1.0\powershell.exe"
cmd = """" & ps & """ -NoProfile -ExecutionPolicy Bypass -File """ & script & """"
code = sh.Run(cmd, 0, True)
WScript.Quit code
