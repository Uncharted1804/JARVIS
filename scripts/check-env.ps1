<#
.SYNOPSIS
  Print tool versions and the state of the configured brain. Never prints secret values.
  Run: powershell -ExecutionPolicy Bypass -File scripts\check-env.ps1
#>
$ErrorActionPreference = 'Continue'
$Root = Split-Path -Parent $PSScriptRoot

function Show-Line($name, $value) { '{0,-24} {1}' -f $name, $value }

function Show-Version($name, [scriptblock]$cmd) {
    if (-not (Get-Command $name -ErrorAction SilentlyContinue)) {
        Show-Line $name 'not found'
        return
    }
    try { $v = (& $cmd 2>&1 | Select-Object -First 1) -as [string] } catch { $v = "error: $($_.Exception.Message)" }
    Show-Line $name $v.Trim()
}

function Test-LoopbackHost([string]$value) {
    # OLLAMA_HOST may be "host", "host:port" or "scheme://host:port".
    $h = $value -replace '^[a-zA-Z]+://', ''
    if ($h.StartsWith('[')) { $h = $h.Substring(1, $h.IndexOf(']') - 1) }
    elseif ($h -match '^[^:]+:\d+$') { $h = $h.Split(':')[0] }
    if ($h -eq 'localhost') { return $true }
    $ip = $null
    if ([System.Net.IPAddress]::TryParse($h, [ref]$ip)) { return [System.Net.IPAddress]::IsLoopback($ip) }
    return $false
}

Write-Host 'JARVIS environment check' -ForegroundColor Cyan
Show-Version 'uv'     { uv --version }
Show-Version 'node'   { node --version }
Show-Version 'npm'    { npm --version }
Show-Version 'git'    { git --version }
Show-Version 'ollama' { ollama --version }

Push-Location $Root
try {
    $py = & uv run --quiet python --version 2>&1
    Show-Line 'python (project .venv)' (($py -as [string]).Trim())
    $envLines = & uv run --quiet python -m jarvis.envcheck 2>$null
} catch {
    Show-Line 'python (project .venv)' 'unavailable (run uv sync)'
    $envLines = @()
} finally { Pop-Location }

$brain = @{}
foreach ($line in $envLines) {
    $kv = ([string]$line).Split('=', 2)
    if ($kv.Count -eq 2) { $brain[$kv[0]] = $kv[1] }
}
if ($brain.ContainsKey('config_error')) { Show-Line 'config' "ERROR: $($brain['config_error'])" }

$provider = $brain['provider']
$model = $brain['model']
Show-Line 'llm.provider' $provider
Show-Line 'llm.model' $model

# OLLAMA_HOST controls where the Ollama *server* listens; it must stay on loopback.
$ollamaHostEnv = $env:OLLAMA_HOST
if ($ollamaHostEnv) {
    if (Test-LoopbackHost $ollamaHostEnv) {
        Show-Line 'OLLAMA_HOST' "$ollamaHostEnv (loopback, ok)"
    } else {
        Show-Line 'OLLAMA_HOST' "$ollamaHostEnv"
        Write-Host "WARNING: OLLAMA_HOST is not a loopback address. Ollama may be reachable from the network. Unset it or set it to 127.0.0.1." -ForegroundColor Yellow
    }
} else {
    Show-Line 'OLLAMA_HOST' 'unset (Ollama defaults to 127.0.0.1, ok)'
}

if ($provider -eq 'ollama') {
    $base = $brain['base_url']
    $reachable = $false
    try {
        $v = Invoke-RestMethod -Uri "$base/api/version" -TimeoutSec 3
        $reachable = $true
        Show-Line 'Ollama reachable' "yes ($base, server $($v.version))"
    } catch {
        Show-Line 'Ollama reachable' "no ($base) - start the Ollama app"
    }
    if ($reachable) {
        try {
            $tags = Invoke-RestMethod -Uri "$base/api/tags" -TimeoutSec 5
            $want = if ($model -match ':') { $model } else { "${model}:latest" }
            $names = @($tags.models | ForEach-Object { $_.model })
            if ($names -contains $want) { Show-Line "$model pulled" 'yes' }
            else { Show-Line "$model pulled" "no - run: ollama pull $model" }
        } catch { Show-Line "$model pulled" 'unknown (could not list models)' }
    }
} elseif ($provider -eq 'claude') {
    # Only for the optional Claude provider: yes/no, never the value.
    function YesNo($b) { if ($b) { 'yes' } else { 'no' } }
    Show-Line 'ANTHROPIC_API_KEY' (YesNo ([bool]$env:ANTHROPIC_API_KEY))
    Show-Line 'Claude credential' $brain['credential']
    if ($brain['credential'] -eq 'extra-missing') {
        Write-Host 'Run: uv sync --extra claude' -ForegroundColor Yellow
    }
}

# Voice (Phase 2a): models, GPU libraries for STT, audio devices. Lists devices only;
# the microphone is never opened here.
Push-Location $Root
try { $voiceLines = & uv run --quiet python -m jarvis.voice.check 2>$null } catch { $voiceLines = @() } finally { Pop-Location }
foreach ($line in $voiceLines) {
    $kv = ([string]$line).Split('=', 2)
    if ($kv.Count -eq 2) { Show-Line $kv[0] $kv[1] }
}
if (($voiceLines -join "`n") -match '(voice|wake)_models=missing') {
    Write-Host 'Run: powershell -ExecutionPolicy Bypass -File scripts\fetch-voice-models.ps1' -ForegroundColor Yellow
}

# MCP (Phase 5a): the pinned filesystem server, installed by scripts\install-mcp.ps1.
# Checks files only; nothing is started or downloaded here.
$mcpPkg = Join-Path $env:LOCALAPPDATA 'JARVIS\mcp\node\node_modules\@modelcontextprotocol\server-filesystem\package.json'
$mcpWant = '2.5.0'
if (Test-Path $mcpPkg) {
    $mcpHave = (Get-Content $mcpPkg -Raw | ConvertFrom-Json).version
    if ($mcpHave -eq $mcpWant) { Show-Line 'MCP files server' "installed ($mcpHave)" }
    else { Show-Line 'MCP files server' "version $mcpHave, want $mcpWant - run: powershell -ExecutionPolicy Bypass -File scripts\install-mcp.ps1" }
} else {
    Show-Line 'MCP files server' 'not installed - run: powershell -ExecutionPolicy Bypass -File scripts\install-mcp.ps1'
}
$mcpBox = Join-Path $env:USERPROFILE 'JARVIS-Files'
Show-Line 'MCP files folder' $(if (Test-Path $mcpBox) { "$mcpBox (exists)" } else { "$mcpBox (created on first use)" })
