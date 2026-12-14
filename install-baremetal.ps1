# Agent Zero bare-metal installer (Windows PowerShell).
#
#   powershell -ExecutionPolicy Bypass -File .\install-baremetal.ps1 -RegisterTasks
#   powershell -ExecutionPolicy Bypass -File .\install-baremetal.ps1
#   powershell -ExecutionPolicy Bypass -File .\install-baremetal.ps1 -WithOffice
#   powershell -ExecutionPolicy Bypass -File .\install-baremetal.ps1 -HostAddr 0.0.0.0 -Port 5080 -AuthLogin admin -AuthPassword "***"
#   powershell -ExecutionPolicy Bypass -File .\install-baremetal.ps1 -Instance my-a0 -DataDir D:\a0-data
#
# -RegisterTasks installs autostart: AgentZeroServer (onlogon) and AgentZeroPerf
# (every 5 minutes, the watchdog). Without it the server only runs when you
# start run-baremetal.ps1 yourself, and scripts\ensure-a0.ps1 reports the
# missing task instead of starting anything.
#
# Docker, A0 Launcher image flows and the A0 Install CLI stay unchanged; this is
# an additional host runtime. A bare-metal instance can be added to A0 Launcher
# as a remote instance and used by the A0 CLI over HTTP/WebSocket.
#requires -Version 5.1
[CmdletBinding()]
param(
    [string]$HostAddr = "127.0.0.1",
    [int]$Port = 5000,
    [string]$DataDir = "",
    [string]$Instance = $(if ($env:A0_INSTANCE) { $env:A0_INSTANCE } else { "agent-zero" }),
    [switch]$NonInteractive,
    [string]$AuthLogin = "",
    [string]$AuthPassword = "",
    [switch]$WithOffice,
    [switch]$WithDesktop,
    [switch]$NoSystemPackages,
    [switch]$PackagesOnly,
    [switch]$NoCli,
    [switch]$NoCompatLinks,
    [switch]$RegisterTasks,
    [string]$Python = "3.12"
)

$ErrorActionPreference = "Stop"
$repo = $PSScriptRoot
Set-Location -LiteralPath $repo

function Write-Step([string]$message) { Write-Host "[INFO] $message" -ForegroundColor Cyan }
function Write-Ok([string]$message) { Write-Host "[ OK ] $message" -ForegroundColor Green }
function Write-Warn([string]$message) { Write-Host "[WARN] $message" -ForegroundColor Yellow }
function Write-Err([string]$message) { Write-Host "[FAIL] $message" -ForegroundColor Red }

# usr/.env is read by python-dotenv (UTF-8, no BOM). Add-Content writes ANSI in
# Windows PowerShell 5.1 and UTF-8 in 7, so a non-ASCII credential would land in
# the wrong encoding depending on the shell. AppendAllText with an explicit
# BOM-less UTF-8 encoder is identical in both versions.
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Add-EnvLine([string]$key, [string]$value) {
    $envFile = Join-Path $repo "usr\.env"
    if (-not (Test-Path -LiteralPath $envFile)) {
        [System.IO.File]::WriteAllText($envFile, "", $Utf8NoBom)
    }
    $exists = Select-String -LiteralPath $envFile -Pattern "^$([regex]::Escape($key))=" -Quiet -ErrorAction SilentlyContinue
    if (-not $exists) {
        [System.IO.File]::AppendAllText($envFile, "$key=$value`r`n", $Utf8NoBom)
    }
}

# .a0-data holds one path and is written by this script and read by
# run-baremetal.ps1 under either PowerShell version, so both use UTF-8.
function Save-DataConf([string]$value) {
    [System.IO.File]::WriteAllText($dataConf, "$value`r`n", $Utf8NoBom)
}

function Read-DataConf() {
    if (-not (Test-Path -LiteralPath $dataConf)) { return "" }
    return ([System.IO.File]::ReadAllText($dataConf, $Utf8NoBom)).Trim()
}

function Seed-Usr([string]$root) {
    $dirs = "agents", "plugins", "skills", "knowledge", "workdir", "uploads", "chats", "scheduler", "memory", "projects"
    New-Item -ItemType Directory -Force -Path $root | Out-Null
    foreach ($dir in $dirs) { New-Item -ItemType Directory -Force -Path (Join-Path $root $dir) | Out-Null }
    $envFile = Join-Path $root ".env"
    if (-not (Test-Path $envFile)) { New-Item -ItemType File -Force -Path $envFile | Out-Null }
}

# $IsWindows does not exist in PowerShell 5.1; test the version first so the
# comparison never depends on an undefined variable.
if ($PSVersionTable.PSVersion.Major -ge 6 -and -not $IsWindows) {
    Write-Err "This installer targets Windows. On macOS/Linux use install-baremetal.sh."
    exit 1
}

# ------------------------------------------------------------------ packages --
function Install-WingetPackage([string]$id) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { return $false }
    Write-Step "winget install $id"
    & winget install --id $id -e --silent --accept-package-agreements --accept-source-agreements | Out-Null
    return ($LASTEXITCODE -eq 0)
}

if (-not $NoSystemPackages) {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        $core = @(
            "Gyan.FFmpeg",
            "UB-Mannheim.TesseractOCR",
            "BurntSushi.ripgrep.MSVC",
            "jqlang.jq",
            "OpenJS.NodeJS.LTS",
            "Microsoft.PowerShell",
            "7zip.7zip"
        )
        foreach ($package in $core) {
            if (-not (Install-WingetPackage $package)) { Write-Warn "winget could not install $package; continuing." }
        }
        if ($WithOffice) {
            if (-not (Install-WingetPackage "TheDocumentFoundation.LibreOffice")) {
                Write-Warn "LibreOffice install failed; the Office plugin will report it as missing."
            }
        }
    } else {
        Write-Warn "winget not found; skipping system packages (install ffmpeg/tesseract/ripgrep/jq/node/7zip manually)."
    }
}
if ($WithDesktop) {
    Write-Warn "The Desktop plugin needs Xpra + XFCE (Linux/X11). It stays unavailable on Windows."
}
if ($PackagesOnly) {
    Write-Ok "System packages processed."
    exit 0
}

# ------------------------------------------------------------------ python ----
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    $uvPath = Join-Path $env:USERPROFILE ".local\bin"
    if (Test-Path (Join-Path $uvPath "uv.exe")) {
        $env:PATH = "$uvPath;$env:PATH"
    } else {
        Write-Step "Installing uv..."
        # Runs only when uv is absent: downloads and executes the official
        # installer, matching the original bootstrap. The remote script's own
        # actions are outside this repository; review it if required.
        # Invoke-RestMethod hands back a byte array for content types it does
        # not deserialize in PowerShell 5.1; .Content is a string in both 5.1
        # and 7, so Invoke-Expression always sees script text.
        $uvInstaller = (Invoke-WebRequest -UseBasicParsing -Uri "https://astral.sh/uv/install.ps1").Content
        Invoke-Expression $uvInstaller
        $env:PATH = "$uvPath;$env:PATH"
    }
}
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { Write-Err "uv installation failed."; exit 1 }

# `uv venv --python 3.12` only *resolves* an interpreter; if none is installed uv
# may refuse instead of fetching one, and the install dies here before any wheel
# is downloaded. Make it explicit and non-fatal: a machine that already has the
# interpreter (or a working .venv) must not be blocked by this.
Write-Step "Ensuring Python $Python is available..."
& uv python install $Python
if ($LASTEXITCODE -ne 0) {
    Write-Warn "uv could not install Python $Python; trying the one already on PATH."
}

# Idempotency: a .venv that already has an interpreter is reused as-is. uv venv
# --allow-existing keeps the directory but never repairs a half-written one, and
# re-creating it over a working environment is the only way to lose the wheels
# that were just installed.
$venvDir = Join-Path $repo ".venv"
$venvPython = Join-Path $venvDir "Scripts\python.exe"
if (Test-Path -LiteralPath $venvPython) {
    Write-Step "Reusing the existing Python environment in .venv."
} else {
    if (Test-Path -LiteralPath $venvDir) {
        # A directory without an interpreter is a failed attempt (an interrupted
        # download, a wrong --python). Move it aside; never delete it.
        $brokenVenv = "$venvDir.incomplete-" + (Get-Date -Format "yyyyMMddHHmmss")
        Write-Warn "Incomplete .venv found (no Scripts\python.exe); moving it to $brokenVenv."
        Move-Item -LiteralPath $venvDir -Destination $brokenVenv
        if (Test-Path -LiteralPath $venvDir) { Write-Err "Could not move the incomplete .venv at $venvDir."; exit 1 }
    }
    Write-Step "Creating Python $Python environment..."
    & uv venv $venvDir --python $Python
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPython)) {
        Write-Err "Could not create the Python environment. Install Python $Python or pass -Python <version>."
        exit 1
    }
}

Write-Step "Installing Python dependencies..."
$env:VIRTUAL_ENV = $venvDir
$env:PATH = (Join-Path $venvDir "Scripts") + ";" + $env:PATH
& uv pip install -r requirements.txt ipython pip setuptools wheel
if ($LASTEXITCODE -ne 0) { Write-Err "Dependency installation failed."; exit 1 }

# 7-Zip is not added to PATH by its installer; expose it for archive extraction.
$sevenZip = Join-Path $env:ProgramFiles "7-Zip"
if (Test-Path (Join-Path $sevenZip "7z.exe")) {
    if (-not ($env:PATH -split ";" | Where-Object { $_ -eq $sevenZip })) {
        $env:PATH = "$sevenZip;$env:PATH"
        try {
            $userPath = [Environment]::GetEnvironmentVariable("PATH", "User")
            if (-not ($userPath -split ";" | Where-Object { $_ -eq $sevenZip })) {
                [Environment]::SetEnvironmentVariable("PATH", "$sevenZip;$userPath", "User")
            }
        } catch { Write-Warn "Could not persist 7-Zip on the user PATH." }
    }
}

# ------------------------------------------------------------------ browser ---
Write-Step "Installing the Patchright Chromium build..."
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $repo "tmp\playwright"
$patchright = Join-Path $venvDir "Scripts\patchright.exe"
if (-not (Test-Path -LiteralPath $patchright)) {
    # The console script is created by pip for the patchright entry point; on
    # Windows the launcher is patchright.exe next to it.
    Write-Warn "patchright.exe is missing from .venv; the Browser tool will report it on first use."
} else {
    & $patchright install chromium --no-shell
    if ($LASTEXITCODE -ne 0) { Write-Warn "Chromium download failed; it retries on first Browser use." }
}

# -------------------------------------------------------------------- data ----
$usr = Join-Path $repo "usr"
$dataConf = Join-Path $repo ".a0-data"
# .a0-data records a decision, including "local". Tracking it separately from
# $DataDir keeps a saved "local" choice from re-opening onboarding on the next
# run (an empty $DataDir means "local", which used to look undecided).
$dataDecided = $false
if (-not $DataDir -and (Test-Path -LiteralPath $dataConf)) {
    $saved = Read-DataConf
    $dataDecided = $true
    if ($saved -and $saved -ne "local") { $DataDir = $saved }
}
# Return every file under a skeleton root, or $null when the walk is ambiguous
# (enumeration error, reparse point) or any non-.gitkeep file is present. A
# false/empty result is the only proof that the root may be moved.
function Get-SkeletonFiles([string]$path) {
    $files = @()
    $stack = New-Object System.Collections.Stack
    $stack.Push($path)
    while ($stack.Count -gt 0) {
        $dir = $stack.Pop()
        $errors = @()
        $children = @(Get-ChildItem -LiteralPath $dir -Force -ErrorAction SilentlyContinue -ErrorVariable errors)
        if ($errors.Count -gt 0) { return $null }
        foreach ($entry in $children) {
            if ($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { return $null }
            if ($entry.PSIsContainer) {
                $stack.Push($entry.FullName)
            } elseif ($entry.Name -ne ".gitkeep") {
                return $null
            } else {
                $files += $entry
            }
        }
    }
    return ,$files
}

function Test-UsrData([string]$path) {
    if (-not (Test-Path -LiteralPath $path)) { return $false }
    # A link counts as data: -Recurse would follow it (in Windows PowerShell 5.1
    # that can walk the whole external tree or loop).
    $item = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
    if (-not $item) { return $true }
    if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { return $true }
    return ($null -eq (Get-SkeletonFiles $path))
}
if (-not $DataDir -and -not $dataDecided -and -not (Test-UsrData $usr)) {
    $fallback = Join-Path $env:USERPROFILE "agent-zero\$Instance\usr"
    if (-not $NonInteractive -and [Environment]::UserInteractive -and -not $env:A0_NO_ONBOARDING) {
        $answer = Read-Host "Agent Zero data directory [$fallback] (enter 'local' to keep $usr)"
        if (-not $answer) { $DataDir = $fallback }
        elseif ($answer -in @("local", "./usr", "usr")) { $DataDir = "" }
        else { $DataDir = $answer }
    } else {
        $DataDir = $fallback
    }
    Save-DataConf $(if ($DataDir) { $DataDir } else { "local" })
}

function New-UsrJunction([string]$link, [string]$target) {
    & cmd.exe ('/c mklink /J "' + $link + '" "' + $target + '"') | Out-Null
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $link)) {
        Write-Err "Could not link $link -> $target. Existing data was not changed."
        return $false
    }
    return $true
}

# Retire the tracked usr skeleton by renaming it. The .gitkeep files are copied
# into the target first so the junction keeps them, and the directory itself is
# preserved as a rename backup - never recursively deleted.
function Retire-UsrSkeleton([string]$path, [string]$target) {
    $root = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
    if (-not $root -or ($root.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
        Write-Err "Refusing to move '$path': root is missing, a link, or unreadable. Nothing was changed."
        exit 1
    }
    $files = Get-SkeletonFiles $path
    if ($null -eq $files) {
        Write-Err "Refusing to move '$path': inspection found data or was ambiguous. Nothing was changed."
        exit 1
    }
    foreach ($file in $files) {
        $relative = $file.FullName.Substring($path.Length).TrimStart([char[]]@('\', '/'))
        $dest = Join-Path $target $relative
        if (Test-Path -LiteralPath $dest) { continue }
        $destDir = Split-Path -Parent $dest
        if ($destDir -and -not (Test-Path -LiteralPath $destDir)) {
            New-Item -ItemType Directory -Force -Path $destDir | Out-Null
        }
        Copy-Item -LiteralPath $file.FullName -Destination $dest -Force
    }
    $backup = "$path.a0-skeleton-" + (Get-Date -Format "yyyyMMddHHmmss") + "-" + [guid]::NewGuid().ToString("N").Substring(0, 8)
    Move-Item -LiteralPath $path -Destination $backup
    if (Test-Path -LiteralPath $path) {
        Write-Err "Could not retire $path. Nothing was deleted."
        exit 1
    }
    return $backup
}

if ($DataDir) {
    # A target equal to, or nested inside, the repository usr directory would
    # migrate the data onto itself and then delete the copy. Compare canonical
    # paths without a trailing separator; either separator is accepted.
    $seps = [char[]]@([System.IO.Path]::DirectorySeparatorChar, [System.IO.Path]::AltDirectorySeparatorChar)
    $dataFull = [System.IO.Path]::GetFullPath($DataDir).TrimEnd($seps)
    $usrFull = [System.IO.Path]::GetFullPath($usr).TrimEnd($seps)
    if ($dataFull -eq $usrFull) {
        Write-Err "Data directory '$DataDir' is the repository usr directory. Nothing to migrate."
        exit 1
    }
    if ($dataFull.StartsWith($usrFull + [System.IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        Write-Err "Data directory '$DataDir' is inside $usr. Choose a directory outside the repository."
        exit 1
    }

    New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
    $isLink = $false
    if (Test-Path -LiteralPath $usr) {
        $isLink = @("Junction", "SymbolicLink") -contains (Get-Item $usr -Force).LinkType
    }

    if ($isLink) {
        # The data already lives elsewhere; only the link can move. Skip when it
        # already points at the requested directory, and never repoint a
        # differing link automatically.
        $currentTarget = (Get-Item -LiteralPath $usr -Force).Target
        if ($currentTarget) {
            $currentTarget = [System.IO.Path]::GetFullPath(@($currentTarget)[0]).TrimEnd('\')
        }
        if ($currentTarget -and $currentTarget -eq $dataFull) {
            Write-Ok "Data directory already linked: $usr -> $dataFull"
        } else {
            Write-Err "usr is already linked to '$currentTarget'. Refusing to repoint it automatically; remove the link deliberately and re-run. Nothing was changed."
            exit 1
        }
    } elseif (-not (Test-Path -LiteralPath $usr)) {
        if (-not (New-UsrJunction $usr $dataFull)) { exit 1 }
    } elseif (Test-UsrData $usr) {
        Write-Err @"
Data directory migration is manual; nothing was changed.
'$usr' contains data. To move it safely:
  1. Stop Agent Zero.
  2. Copy '$usr' into '$DataDir' (for example: robocopy '$usr' '$DataDir' /E /XJ /COPY:DAT).
  3. Verify the copy, then rename '$usr' to '$usr.a0-backup-<date>'.
  4. Re-run this installer with the same -DataDir to create the junction on the empty root.
  5. Remove the backup yourself after verification.
"@
        exit 1
    } else {
        $backup = Retire-UsrSkeleton $usr $dataFull
        if (-not (New-UsrJunction $usr $dataFull)) {
            if (Test-Path -LiteralPath $usr) {
                Write-Err "Junction creation left '$usr' present. The original skeleton is preserved at '$backup'. Remove the partial path yourself; nothing was deleted."
                exit 1
            }
            try {
                Move-Item -LiteralPath $backup -Destination $usr -ErrorAction Stop
            } catch {
                Write-Err "Restore failed ($($_.Exception.Message)); the original skeleton is preserved at '$backup'. Nothing was deleted."
                exit 1
            }
            if (-not (Test-Path -LiteralPath $usr) -or (Test-Path -LiteralPath $backup)) {
                Write-Err "Restore did not complete; the original skeleton is preserved at '$backup'. Nothing was deleted."
                exit 1
            }
            Write-Err "Junction creation failed; restored $usr from $backup. Nothing was deleted."
            exit 1
        }
        Write-Ok "Junction created at $usr -> $dataFull (skeleton retired to $backup)."
    }
}
Seed-Usr $usr
Add-EnvLine "A0_LOCAL_RUNTIME" "true"
if ($AuthLogin) {
    Add-EnvLine "AUTH_LOGIN" $AuthLogin
    if ($AuthPassword) { Add-EnvLine "AUTH_PASSWORD" $AuthPassword }
} elseif ($HostAddr -notin @("127.0.0.1", "localhost")) {
    Write-Warn "Binding $HostAddr without authentication. Add -AuthLogin USER -AuthPassword PASS before exposing this instance."
}

# ---------------------------------------------------------- compat junctions --
if (-not $NoCompatLinks) {
    $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
    $venv = Join-Path $repo ".venv"
    $links = @{
        "C:\a0"            = $repo
        "C:\exe"           = (Join-Path $repo "docker\run\fs\exe")
        "C:\opt\venv-a0"   = $venv
        "C:\opt\venv"      = $venv
    }
    if ($isAdmin) {
        New-Item -ItemType Directory -Force -Path "C:\opt" | Out-Null
        foreach ($link in $links.Keys) {
            if (Test-Path $link) {
                $existing = Get-Item $link -Force
                if ($existing.LinkType -eq "Junction") { continue }
                Write-Warn "$link already exists; leaving it."
                continue
            }
            cmd /c mklink /J "$link" "$($links[$link])" | Out-Null
            if ($LASTEXITCODE -eq 0) { Write-Ok "Linked $link" } else { Write-Warn "Could not create $link" }
        }
        $hosts = Join-Path $env:SystemRoot "System32\drivers\etc\hosts"
        if (-not (Select-String -Path $hosts -Pattern "host\.docker\.internal" -Quiet -ErrorAction SilentlyContinue)) {
            Add-Content -Path $hosts -Value "127.0.0.1 host.docker.internal"
            Write-Ok "Added host.docker.internal to the hosts file."
        }
    } else {
        Write-Warn "Container-path junctions need an elevated PowerShell; run this script as Administrator to add them."
    }
}

# ------------------------------------------------------------------ A0 CLI ----
if (-not $NoCli) {
    $cliOk = $false
    if (Get-Command a0 -ErrorAction SilentlyContinue) {
        & a0 --version *> $null
        $cliOk = ($LASTEXITCODE -eq 0)
    }
    if (-not $cliOk) {
        Write-Step "Installing the A0 CLI (a0-connector)..."
        try {
            Invoke-RestMethod https://raw.githubusercontent.com/agent0ai/a0-connector/main/install.ps1 | Invoke-Expression
            $cliOk = $true
        } catch { Write-Warn "A0 CLI installation failed; install it later from a0-connector." }
    }
    if ($cliOk) { Write-Ok "A0 CLI available." }
}

# ------------------------------------------------------------------- tasks ---
# Task Scheduler starts an action with CWD=%SystemRoot%\System32, so every path
# handed to a task must be absolute: a relative .\run-baremetal.ps1 resolves
# against System32 and fails. Registration is idempotent: Get-ScheduledTask runs
# first and an existing task is left untouched, so re-running the installer
# never duplicates or fails.
#
# The tasks use the ScheduledTasks cmdlets rather than `schtasks /tr`: Windows
# PowerShell 5.1 passes embedded quotes to native executables unescaped, so any
# repository path containing a space corrupts the /tr argument. -Argument takes
# a raw string, so quoting stays under our control.
#
# If the server task dies right after its action exits on some builds (Task
# Scheduler can tear down the action's process tree), register AgentZeroServer
# with -Execute powershell.exe and the -File argument instead of wscript.exe.
if ($RegisterTasks) {
    $vbs = Join-Path $repo "scripts\run-hidden.vbs"
    $hasVbs = Test-Path -LiteralPath $vbs
    $runScript = Join-Path $repo "run-baremetal.ps1"
    $watchScript = Join-Path $repo "scripts\ensure-a0.ps1"
    $taskFailed = $false

    if (-not (Test-Path -LiteralPath $runScript)) { Write-Err "Cannot register tasks: $runScript is missing."; exit 1 }
    if (-not (Test-Path -LiteralPath $watchScript)) { Write-Err "Cannot register tasks: $watchScript is missing."; exit 1 }
    if (-not $hasVbs) { Write-Warn "scripts\run-hidden.vbs not found; tasks fall back to powershell.exe -WindowStyle Hidden." }

    function Get-TaskActionParts([string]$script) {
        if ($hasVbs) {
            return @{ Execute = "wscript.exe"; Argument = ('"{0}" "{1}"' -f $vbs, $script) }
        }
        return @{
            Execute  = "powershell.exe"
            Argument = ('-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}"' -f $script)
        }
    }

    function Register-A0Task([string]$name, [string]$script, $trigger, [string]$schedule) {
        $existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        if ($existing) {
            Write-Ok "Task $name already present; left unchanged."
            return
        }
        $parts = Get-TaskActionParts $script
        Write-Step ("schtasks /create /tn {0} /sc {1} /tr '{2} {3}'" -f $name, $schedule, $parts.Execute, $parts.Argument)
        try {
            $action = New-ScheduledTaskAction -Execute $parts.Execute -Argument $parts.Argument
            $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew
            # The default ExecutionTimeLimit is three days, which Task Scheduler
            # would use to kill a long-running server; PT0S means "no limit".
            $settings.ExecutionTimeLimit = "PT0S"
            Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Description "Agent Zero bare metal: $script" | Out-Null
            Write-Ok "Registered $name."
        } catch {
            Write-Warn "Could not register ${name}: $($_.Exception.Message)"
            Write-Warn "Create it from an elevated PowerShell, or run: schtasks /create /tn $name /sc $schedule /tr `"$($parts.Execute) $($parts.Argument)`""
            $script:taskFailed = $true
        }
    }

    # The tasks inherit the user environment, so persist the bind values chosen
    # here. The server, the watchdog probe and the printed URL then agree.
    [Environment]::SetEnvironmentVariable("A0_HOST", $HostAddr, "User")
    [Environment]::SetEnvironmentVariable("A0_PORT", "$Port", "User")
    Write-Ok "Saved A0_HOST=$HostAddr and A0_PORT=$Port for the scheduled tasks."

    Register-A0Task "AgentZeroServer" $runScript (New-ScheduledTaskTrigger -AtLogOn) "onlogon"
    # Omit -RepetitionDuration: for repetitionType/Duration, "no value" is the
    # documented infinite form and the minimum legal value is PT1M (PT0S is the
    # infinite spelling of ExecutionTimeLimit, a different field).
    $perfTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)
    Register-A0Task "AgentZeroPerf" $watchScript $perfTrigger "every 5 minutes"

    if ($taskFailed) {
        Write-Warn "Scheduled tasks are incomplete; scripts\ensure-a0.ps1 reports a missing task instead of starting the server."
    }
}

# ------------------------------------------------------------------ summary ----
$url = "http://${HostAddr}:$Port"
Write-Ok "Agent Zero bare metal is installed."
Write-Host ""
Write-Host "  Start:        powershell -ExecutionPolicy Bypass -File .\run-baremetal.ps1"
if ($RegisterTasks -and -not $taskFailed) {
    Write-Host "  Autostart:    tasks AgentZeroServer (onlogon) + AgentZeroPerf (every 5 min) registered"
} elseif ($RegisterTasks) {
    Write-Host "  Autostart:    INCOMPLETE - see the warnings above, then re-run with -RegisterTasks"
} else {
    Write-Host "  Autostart:    not installed (no -RegisterTasks)"
}
Write-Host "  Web UI:       $url"
Write-Host "  Launcher:     Instances -> Add remote instance -> $url"
Write-Host "  A0 CLI:       a0 headless --host $url -p `"hello`""
Write-Host "  Docker mode:  unchanged (docker/, DockerfileLocal, launcher-managed images)"
Write-Host "  Catalog:      C:\a0, C:\exe, C:\opt\venv[-a0] junctions (Administrator) + hosts entry"
Write-Host ""
if (-not $RegisterTasks) {
    # Never leave this silent: a user who skips the switch otherwise discovers the
    # missing watchdog only when scripts\ensure-a0.ps1 warns at runtime.
    Write-Warn "Autostart not installed (no -RegisterTasks). The watchdog will not run; re-run with -RegisterTasks to enable it."
}
