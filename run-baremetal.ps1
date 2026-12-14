# Agent Zero bare metal launcher (Windows PowerShell).
# Start:  .\run-baremetal.ps1
# Env:    A0_HOST, A0_PORT, A0_DATA_DIR, SEARXNG_URL, ALLOWED_ORIGINS
#requires -Version 5.1
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

$port = if ($env:A0_PORT) { $env:A0_PORT } else { "5000" }
$hostAddr = if ($env:A0_HOST) { $env:A0_HOST } else { "127.0.0.1" }
$env:A0_LOCAL_RUNTIME = if ($env:A0_LOCAL_RUNTIME) { $env:A0_LOCAL_RUNTIME } else { "true" }
$env:PATH = "$PSScriptRoot\.venv\Scripts;$env:PATH"
$env:PLAYWRIGHT_BROWSERS_PATH = if ($env:PLAYWRIGHT_BROWSERS_PATH) { $env:PLAYWRIGHT_BROWSERS_PATH } else { "$PSScriptRoot\tmp\playwright" }
# Fast start: never block HTTP on the embedding warm-up. Warm it in the background
# so the first chat turn does not pay ~7s loading the model (A0_PRELOAD=0 keeps it
# lazy and saves ~1.7GB RSS while unused).
$env:A0_LAZY_WEBUI = if ($env:A0_LAZY_WEBUI) { $env:A0_LAZY_WEBUI } else { "1" }
$env:A0_PRELOAD_WAIT = if ($env:A0_PRELOAD_WAIT) { $env:A0_PRELOAD_WAIT } else { "0" }
$env:A0_PRELOAD = if ($env:A0_PRELOAD) { $env:A0_PRELOAD } else { "1" }
# Local embeddings through onnxruntime instead of torch (-~400 MB RSS, ~-9 s load).
# Vectors are identical to sentence-transformers; set A0_EMBEDDING_BACKEND=st to disable.
$env:A0_EMBEDDING_BACKEND = if ($env:A0_EMBEDDING_BACKEND) { $env:A0_EMBEDDING_BACKEND } else { "onnx" }
# onnxruntime and faiss/sklearn each ship an OpenMP runtime; Intel's guard aborts
# the process on the duplicate. Standard workaround for this stack.
$env:KMP_DUPLICATE_LIB_OK = if ($env:KMP_DUPLICATE_LIB_OK) { $env:KMP_DUPLICATE_LIB_OK } else { "TRUE" }

# Local gateways must bypass any proxy.
$loopbackNoProxy = "localhost,127.0.0.1,::1,host.docker.internal"
if ($env:NO_PROXY) {
    if ($env:NO_PROXY -notmatch "127\.0\.0\.1") { $env:NO_PROXY = "$env:NO_PROXY,$loopbackNoProxy" }
} else {
    $env:NO_PROXY = $loopbackNoProxy
}
$env:no_proxy = $env:NO_PROXY

# Validate the port before it reaches .NET: a non-numeric A0_PORT (a typo, or a
# stray "5000 " from a script) used to throw inside Get-NetTCPConnection.
$portNumber = 0
if (-not [int]::TryParse($port, [ref]$portNumber) -or $portNumber -lt 1 -or $portNumber -gt 65535) {
    Write-Error "A0_PORT='$port' is not a valid port (1-65535)."
    exit 1
}
$port = "$portNumber"

# Get-NetTCPConnection exists from Windows 8/Server 2012 on; Windows 7 and
# Server 2008 R2 fall back to netstat so the check does not silently pass.
$busy = $null
if (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue) {
    $busy = Get-NetTCPConnection -LocalPort $portNumber -State Listen -ErrorAction SilentlyContinue
} else {
    $busy = & netstat.exe -ano -p TCP | Select-String -Pattern "LISTENING" |
        Where-Object { $_.Line -match "[:.]$portNumber\s" } | Select-Object -First 1
}
if ($busy) {
    $owner = ($busy | Select-Object -First 1).OwningProcess
    if (-not $owner -and $busy -is [System.Management.Automation.MatchInfo]) {
        # netstat fallback: the PID is the last column.
        $owner = ($busy.Line.Trim() -split "\s+")[-1]
    }
    $proc = Get-Process -Id $owner -ErrorAction SilentlyContinue
    $ownerName = if ($proc) { $proc.ProcessName } else { "unknown" }
    Write-Error "Port $portNumber is already in use by PID $owner ($ownerName). Stop the other Agent Zero instance or set A0_PORT."
    exit 1
}

$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    Write-Error "Missing .venv. Run: powershell -ExecutionPolicy Bypass -File .\install-baremetal.ps1"
    exit 1
}

# Does usr hold real data? A top-level-only scan misses everything below the
# seeded subdirectories (usr/chats/*.json), while -Recurse follows junctions in
# Windows PowerShell 5.1 and can walk an external tree or loop. Walk explicitly
# and never descend into a reparse point.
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

function Test-HasUserData([string]$path) {
    if (-not (Test-Path -LiteralPath $path)) { return $false }
    $item = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
    if (-not $item) { return $true }
    if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { return $true }
    return ($null -eq (Get-SkeletonFiles $path))
}

# Retire the tracked usr skeleton by renaming it. mklink fails when the link name
# already exists ("Cannot create a file when that file already exists"), so a
# fresh checkout - usr/ present but holding only the .gitkeep skeleton - is
# renamed aside. The .gitkeep files are copied into the target first so the
# junction keeps them and git status stays clean; the directory is preserved,
# never recursively deleted.
function Retire-UsrSkeleton([string]$path, [string]$target) {
    $root = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
    if (-not $root -or ($root.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
        Write-Error "Refusing to move '$path': root is missing, a link, or unreadable. Nothing was changed."
        exit 1
    }
    $files = Get-SkeletonFiles $path
    if ($null -eq $files) {
        Write-Error "Refusing to move '$path': inspection found data or was ambiguous. Nothing was changed."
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
        Write-Error "Could not retire $path. Nothing was deleted."
        exit 1
    }
    return $backup
}

# Data directory: env > saved .a0-data > ~/agent-zero/<instance>/usr (launcher layout).
# .a0-data is written by install-baremetal.ps1 as BOM-less UTF-8; Get-Content
# decodes ANSI in Windows PowerShell 5.1, so read it explicitly to keep a path
# with non-ASCII characters intact.
$dataConf = Join-Path $PSScriptRoot ".a0-data"
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
if (-not $env:A0_DATA_DIR -and (Test-Path -LiteralPath $dataConf)) {
    $saved = ([System.IO.File]::ReadAllText($dataConf, $utf8NoBom)).Trim()
    if ($saved -and $saved -ne "local") { $env:A0_DATA_DIR = $saved }
}
if (-not $env:A0_DATA_DIR -and -not (Test-Path $dataConf)) {
    $usrPath = Join-Path $PSScriptRoot "usr"
    $hasData = Test-HasUserData $usrPath
    $instance = if ($env:A0_INSTANCE) { $env:A0_INSTANCE } else { "agent-zero" }
    $fallback = Join-Path $env:USERPROFILE "agent-zero\$instance\usr"
    if (-not $hasData) {
        $answer = ""
        if ([Environment]::UserInteractive -and -not $env:A0_NO_ONBOARDING) {
            $answer = Read-Host "Agent Zero data directory [$fallback] (enter 'local' to keep $usrPath)"
        }
        if (-not $answer) { $env:A0_DATA_DIR = $fallback }
        elseif ($answer -notin @("local", "./usr", "usr")) { $env:A0_DATA_DIR = $answer }
        $confValue = if ($env:A0_DATA_DIR) { $env:A0_DATA_DIR } else { "local" }
        [System.IO.File]::WriteAllText($dataConf, "$confValue`r`n", $utf8NoBom)
    }
}

# Optional external data directory via an NTFS junction.
# cmd.exe needs the paths quoted: a repository or data directory containing a
# space used to produce a broken mklink. Existing local data is never replaced
# or deleted here - migration belongs to install-baremetal.ps1 -DataDir.
if ($env:A0_DATA_DIR) {
    $usr = Join-Path $PSScriptRoot "usr"
    $dataDir = [System.IO.Path]::GetFullPath($env:A0_DATA_DIR).TrimEnd('\')

    # A target equal to, or nested inside, the repository usr directory would
    # copy the skeleton onto itself, delete the tree, and then fail to link -
    # destroying the data the run was meant to keep. A0_DATA_DIR persists at
    # User scope, so a stale or hand-set value can do this on every launch.
    # Same canonical comparison the installer performs.
    $seps = [char[]]@([System.IO.Path]::DirectorySeparatorChar, [System.IO.Path]::AltDirectorySeparatorChar)
    $usrFull = [System.IO.Path]::GetFullPath($usr).TrimEnd($seps)
    $dataFull = [System.IO.Path]::GetFullPath($dataDir).TrimEnd($seps)
    if ($dataFull -eq $usrFull) {
        Write-Error "A0_DATA_DIR is the repository usr directory ($usr). Refusing to link a directory to itself."
        exit 1
    }
    if ($dataFull.StartsWith($usrFull + [System.IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        Write-Error "A0_DATA_DIR is inside $usr. Choose a directory outside the repository."
        exit 1
    }

    # Get-Item reports a reparse point even when its target is gone, which
    # Test-Path does not; checking the attribute catches a dangling junction
    # instead of failing to create a second link over it.
    $item = Get-Item -LiteralPath $usr -Force -ErrorAction SilentlyContinue
    $isLink = [bool]($item -and ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint))
    $skipLink = $false

    if (-not $isLink) {
        if (-not (Test-Path -LiteralPath $dataDir)) {
            New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
        }
        if (Test-Path -LiteralPath $usr) {
            # Never delete existing local data from the launcher. Judge real data,
            # not the entry count: a fresh checkout ships only the tracked
            # usr/**/.gitkeep skeleton, so counting entries (or even entries minus
            # .gitkeep, which still counts the seeded subdirectories) would skip
            # the link on the very install that just chose an external directory.
            if (Test-HasUserData $usr) {
                Write-Warning "A0_DATA_DIR ignored: $usr already contains data. Use install-baremetal.ps1 -DataDir to migrate."
                $skipLink = $true
            }
        }
        if (-not $skipLink) {
            # mklink refuses to create a link whose name already exists. A
            # skeleton root is renamed (preserved), never recursively removed.
            $skeletonBackup = ""
            if (Test-Path -LiteralPath $usr) {
                $skeletonBackup = Retire-UsrSkeleton $usr $dataDir
            }
            & cmd.exe ('/c mklink /J "' + $usr + '" "' + $dataDir + '"') | Out-Null
            if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $usr)) {
                if ($skeletonBackup) {
                    if (Test-Path -LiteralPath $usr) {
                        Write-Error "Junction creation left '$usr' present. The original skeleton is preserved at '$skeletonBackup'. Remove the partial path yourself; nothing was deleted."
                        exit 1
                    }
                    try {
                        Move-Item -LiteralPath $skeletonBackup -Destination $usr -ErrorAction Stop
                    } catch {
                        Write-Error "Restore failed ($($_.Exception.Message)); the original skeleton is preserved at '$skeletonBackup'. Nothing was deleted."
                        exit 1
                    }
                    if (-not (Test-Path -LiteralPath $usr) -or (Test-Path -LiteralPath $skeletonBackup)) {
                        Write-Error "Restore did not complete; the original skeleton is preserved at '$skeletonBackup'. Nothing was deleted."
                        exit 1
                    }
                    Write-Error "Could not link $usr -> $dataDir; restored $usr from $skeletonBackup. Nothing was deleted."
                } else {
                    Write-Error "Could not link $usr -> $dataDir. Set A0_DATA_DIR to an empty directory outside the repository."
                }
                exit 1
            }
        }
    } else {
        # Already a link: only complain when it does not point where the
        # environment asked, so a normal restart stays silent.
        $target = $item.Target
        if ($target) { $target = [System.IO.Path]::GetFullPath(@($target)[0]).TrimEnd('\') }
        if (-not $target -or $target -ne $dataDir) {
            Write-Warning "A0_DATA_DIR ignored: $usr is already linked to $target. Re-point it with install-baremetal.ps1 -DataDir."
        }
    }
}

$dirs = "agents", "plugins", "skills", "knowledge", "workdir", "uploads", "chats", "scheduler", "memory", "projects"
foreach ($dir in $dirs) {
    New-Item -ItemType Directory -Force -Path (Join-Path $PSScriptRoot "usr\$dir") | Out-Null
}

$origins = @("http://localhost:$port", "http://127.0.0.1:$port")
if ($hostAddr -in @("0.0.0.0", "::")) {
    $hostName = $env:COMPUTERNAME
    if ($hostName) { $origins += "http://${hostName}:$port" }
    try {
        $ip = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
            Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" } |
            Select-Object -First 1 -ExpandProperty IPAddress)
        if ($ip) { $origins += "http://${ip}:$port" }
    } catch { }
} else {
    $origins += "http://${hostAddr}:$port"
}
if ($env:ALLOWED_ORIGINS) {
    $origins += $env:ALLOWED_ORIGINS -split ','
}
$env:ALLOWED_ORIGINS = (($origins | ForEach-Object { $_.Trim() } | Where-Object { $_ }) | Select-Object -Unique) -join ","

# See run_ui.py:88-96: threaded litellm preload is unsafe because its logging
# filter re-enters the module lock, so do it synchronously before the port binds.
# Without this the import happens lazily and can race the first log record.
if (-not $env:A0_PRELOAD_LLM_SYNC) { $env:A0_PRELOAD_LLM_SYNC = "1" }
# run_ui.py parses --key=value pairs, so keep the "=" form; separate arguments
# would be ignored by runtime.get_arg and the server would bind the default.
$env:VIRTUAL_ENV = Join-Path $PSScriptRoot ".venv"
& $python run_ui.py "--host=$hostAddr" "--port=$port" @args
exit $LASTEXITCODE
