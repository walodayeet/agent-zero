# One-shot install for the ported A0 tree. Run from the repo root in PowerShell.
# Idempotent: safe to re-run after a failure.
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$log = Join-Path $PSScriptRoot "install-port.log"
function Step($m) { $line = "[{0:HH:mm:ss}] {1}" -f (Get-Date), $m; Write-Host $line; Add-Content -Path $log -Value $line }
function Fail($m) { $line = "[{0:HH:mm:ss}] FAIL {1}" -f (Get-Date), $m; Write-Host $line -ForegroundColor Red; Add-Content -Path $log -Value $line; exit 1 }

Step "1/5 uv present?"
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Step "installing uv"
    Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
    $env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"
}
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { Fail "uv unavailable" }

Step "2/5 ensuring Python 3.12 (uv-managed, no system changes)"
& uv python install 3.12
if ($LASTEXITCODE -ne 0) { Step "uv python install failed; will try an existing interpreter" }

Step "3/5 creating .venv"
& uv venv .venv --python 3.12 --allow-existing
if ($LASTEXITCODE -ne 0 -and -not (Test-Path ".venv\Scripts\python.exe")) { Fail "venv creation failed" }
$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
Step "venv python: $(& $py -V 2>&1)"

Step "4/5 installing dependencies (several minutes, CPU-heavy)"
$env:VIRTUAL_ENV = Join-Path $PSScriptRoot ".venv"
& uv pip install -r requirements.txt ipython pip setuptools wheel
if ($LASTEXITCODE -ne 0) { Fail "dependency install failed (see install-port.log)" }

Step "5/5 plugin install hooks"
& $py _a0_firstrun.py
$rc = $LASTEXITCODE
if ($rc -ne 0) { Step "first-run reported issues (rc=$rc); continuing - most plugins still work" }

Step "DONE. Start with: .\run-baremetal.ps1  then open http://127.0.0.1:5000"
Step "Mnemosyne embeddings are NOT installed by default. To add them (~200 MB):"
Step "  `$env:A0_MNEMOSYNE_AUTO_INSTALL='1'; & `"$py`" _a0_firstrun.py"
