<#
.SYNOPSIS
  Print tool versions and whether a Claude credential is present (yes/no only; never values).
  Run: powershell -ExecutionPolicy Bypass -File scripts\check-env.ps1
#>
$ErrorActionPreference = 'Continue'
$Root = Split-Path -Parent $PSScriptRoot

function Show-Version($name, [scriptblock]$cmd) {
    if (-not (Get-Command $name -ErrorAction SilentlyContinue)) {
        '{0,-22} {1}' -f $name, 'not found'
        return
    }
    try { $v = (& $cmd 2>&1 | Select-Object -First 1) -as [string] } catch { $v = "error: $($_.Exception.Message)" }
    '{0,-22} {1}' -f $name, $v.Trim()
}

Write-Host 'JARVIS environment check' -ForegroundColor Cyan
Show-Version 'uv'   { uv --version }
Show-Version 'node' { node --version }
Show-Version 'npm'  { npm --version }
Show-Version 'git'  { git --version }
Show-Version 'ant'  { ant --version }

Push-Location $Root
try {
    $py = & uv run --quiet python --version 2>&1
    '{0,-22} {1}' -f 'python (project .venv)', ($py -as [string]).Trim()
} catch { '{0,-22} {1}' -f 'python (project .venv)', 'unavailable (run uv sync)' }
finally { Pop-Location }

function YesNo($b) { if ($b) { 'yes' } else { 'no' } }
'{0,-22} {1}' -f 'ANTHROPIC_API_KEY', (YesNo ([bool]$env:ANTHROPIC_API_KEY))
'{0,-22} {1}' -f '  (user env var)', (YesNo ([bool][Environment]::GetEnvironmentVariable('ANTHROPIC_API_KEY', 'User')))

# Ask the SDK itself whether it can resolve a credential (env var or `ant auth login`
# profile). Prints yes/no only; makes no network call.
Push-Location $Root
try {
    $cred = & uv run --quiet python -m jarvis.credcheck 2>$null
    '{0,-22} {1}' -f 'Claude credential', (($cred -as [string]).Trim())
} catch { '{0,-22} {1}' -f 'Claude credential', 'unknown (run uv sync)' }
finally { Pop-Location }
