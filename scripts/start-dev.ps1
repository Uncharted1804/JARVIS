<#
.SYNOPSIS
  Start the JARVIS Bridge (backend) and Face (Vite dev server), then open the browser.

.DESCRIPTION
  - Checks that uv and node/npm are installed, and that Ollama answers on its loopback
    URL (default brain, ADR-0005). It never installs or launches Ollama.
  - Installs project-local dependencies only (uv sync, npm ci / npm install in frontend\).
  - Starts the Bridge, waits for /health, reads the per-launch token file, then starts Vite
    with VITE_JARVIS_TOKEN set for that child process only (dev-only token handoff).
  - Ctrl+C stops both. No admin rights needed; execution policy is not changed.

  If script execution is blocked, run it per-invocation:
    powershell -ExecutionPolicy Bypass -File scripts\start-dev.ps1
#>
[CmdletBinding()]
param(
    [switch]$NoBrowser,
    [switch]$SkipInstall
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Frontend = Join-Path $Root 'frontend'
$BridgeUrl = 'http://127.0.0.1:8765'
$FaceUrl = 'http://127.0.0.1:5173'
$base = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { Join-Path $HOME 'AppData\Local' }
$TokenFile = Join-Path $base 'JARVIS\session.token'

function Write-Step($msg) { Write-Host "[jarvis] $msg" -ForegroundColor Cyan }
function Fail($msg) { Write-Host "[jarvis] $msg" -ForegroundColor Red; exit 1 }

function Test-PortFree([int]$port) {
    $c = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
    return -not $c
}

function Wait-Http([string]$url, [int]$seconds, $proc) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        if ($proc -and $proc.HasExited) { return $false }
        try {
            $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 2
            if ($r.StatusCode -eq 200) { return $true }
        } catch { Start-Sleep -Milliseconds 300 }
    }
    return $false
}

function Stop-Tree($proc) {
    if ($proc -and -not $proc.HasExited) {
        & taskkill.exe /PID $proc.Id /T /F 2>$null | Out-Null
    }
}

# --- prerequisites ---------------------------------------------------------------------
foreach ($tool in 'uv', 'node', 'npm') {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        Fail "$tool not found. See README.md > Quick start for install links."
    }
}
foreach ($p in 8765, 5173) {
    if (-not (Test-PortFree $p)) { Fail "Port $p is already in use. Stop the other process first." }
}

# --- project-local dependencies --------------------------------------------------------
if (-not $SkipInstall) {
    Write-Step 'uv sync (Python deps into .venv)'
    Push-Location $Root
    # --inexact keeps optional extras you installed (voice-gpu, claude); a plain sync
    # would uninstall them and silently move speech recognition to the CPU.
    try { & uv sync --quiet --inexact; if ($LASTEXITCODE) { Fail 'uv sync failed' } } finally { Pop-Location }

    Push-Location $Frontend
    try {
        if (Test-Path 'package-lock.json') {
            if (-not (Test-Path 'node_modules')) {
                Write-Step 'npm ci (frontend deps into frontend\node_modules)'
                & npm ci --no-audit --no-fund; if ($LASTEXITCODE) { Fail 'npm ci failed' }
            }
        } else {
            Write-Step 'npm install (frontend deps)'
            & npm install --no-audit --no-fund; if ($LASTEXITCODE) { Fail 'npm install failed' }
        }
    } finally { Pop-Location }
}

# --- brain ----------------------------------------------------------------------------
# Read the configured provider (config/jarvis.toml + jarvis.local.toml + JARVIS_* env).
Push-Location $Root
try { $envLines = & uv run --quiet python -m jarvis.envcheck } finally { Pop-Location }
$brain = @{}
foreach ($line in $envLines) {
    $kv = ([string]$line).Split('=', 2)
    if ($kv.Count -eq 2) { $brain[$kv[0]] = $kv[1] }
}
if ($brain.ContainsKey('config_error')) { Fail "config error: $($brain['config_error'])" }
if ($brain['provider'] -eq 'ollama') {
    $ollamaUrl = $brain['base_url']
    $ok = $false
    try {
        $v = Invoke-RestMethod -Uri "$ollamaUrl/api/version" -TimeoutSec 3
        $ok = $true
    } catch { $ok = $false }
    if (-not $ok) { Fail "Ollama isn't answering on $ollamaUrl. Start the Ollama app, then run this script again." }
    Write-Step "Ollama $($v.version) on $ollamaUrl, model $($brain['model'])"
} elseif ($brain['provider'] -eq 'claude') {
    Write-Step "provider: claude ($($brain['model'])), credential present: $($brain['credential'])"
}

$bridge = $null
$face = $null
try {
    # --- Bridge ------------------------------------------------------------------------
    if (Test-Path $TokenFile) { Remove-Item $TokenFile -Force }  # never reuse a stale token
    Write-Step "starting Bridge on $BridgeUrl"
    $bridge = Start-Process -FilePath 'uv' -ArgumentList 'run', '--quiet', 'python', '-m', 'jarvis' `
        -WorkingDirectory $Root -NoNewWindow -PassThru
    if (-not (Wait-Http "$BridgeUrl/health" 60 $bridge)) { Fail 'Bridge did not become healthy (see output above).' }

    $deadline = (Get-Date).AddSeconds(10)
    while (-not (Test-Path $TokenFile) -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 200 }
    if (-not (Test-Path $TokenFile)) { Fail "token file not found at $TokenFile" }
    $token = (Get-Content -Raw -Path $TokenFile).Trim()

    $healthNow = Invoke-RestMethod -Uri "$BridgeUrl/health" -TimeoutSec 10
    $llm = $healthNow.llm
    $voice = $healthNow.voice
    if ($voice -and $voice.enabled -and -not $voice.models_present) {
        Write-Host "[jarvis] Voice models aren't downloaded; voice is off until you run: powershell -ExecutionPolicy Bypass -File scripts\fetch-voice-models.ps1" -ForegroundColor Yellow
    }
    if ($llm.provider -eq 'ollama' -and $llm.model_present -eq $false) {
        Write-Host "[jarvis] Model $($llm.model) isn't downloaded. Run: ollama pull $($llm.model)  (the UI will start but chat will fail)" -ForegroundColor Yellow
    }
    if ($llm.provider -eq 'claude' -and $llm.credential_present -eq $false) {
        Write-Host "[jarvis] No Claude credential found. Run 'ant auth login' or set ANTHROPIC_API_KEY (user env var). The UI will start but chat will fail." -ForegroundColor Yellow
    }

    # --- Face (Vite) -------------------------------------------------------------------
    Write-Step "starting Face on $FaceUrl"
    # Set the token only in this process's environment, just long enough to spawn Vite.
    $env:VITE_JARVIS_TOKEN = $token
    try {
        $face = Start-Process -FilePath 'npm.cmd' -ArgumentList 'run', 'dev', '--silent' `
            -WorkingDirectory $Frontend -NoNewWindow -PassThru
    } finally {
        Remove-Item Env:\VITE_JARVIS_TOKEN -ErrorAction SilentlyContinue
        $token = $null
    }
    if (-not (Wait-Http $FaceUrl 60 $face)) { Fail 'Vite dev server did not start.' }

    if (-not $NoBrowser) { Start-Process $FaceUrl }
    Write-Step "JARVIS is up: $FaceUrl  (Ctrl+C to stop both)"

    while (-not $bridge.HasExited -and -not $face.HasExited) { Start-Sleep -Seconds 1 }
    if ($bridge.HasExited) { Write-Host '[jarvis] Bridge exited.' -ForegroundColor Yellow }
    if ($face.HasExited) { Write-Host '[jarvis] Vite exited.' -ForegroundColor Yellow }
}
finally {
    Write-Step 'stopping'
    Stop-Tree $face
    Stop-Tree $bridge
    if (Test-Path $TokenFile) { Remove-Item $TokenFile -Force -ErrorAction SilentlyContinue }
}
