<#
.SYNOPSIS
  Install the pinned MCP servers JARVIS runs (Phase 5a: the filesystem server) into
  %LOCALAPPDATA%\JARVIS\mcp\node, from the lockfile in config\mcp. Prints the entry path.
  At runtime JARVIS runs `node <entry>` directly: no npx and no download at startup.
  Idempotent: an install that already matches the pinned version is left alone.
  Run: powershell -ExecutionPolicy Bypass -File scripts\install-mcp.ps1
#>
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Pkg = '@modelcontextprotocol/server-filesystem'
$Version = '2.5.0'
$Prefix = Join-Path $env:LOCALAPPDATA 'JARVIS\mcp\node'
$LockDir = Join-Path $Root 'config\mcp'

if (-not (Get-Command node -ErrorAction SilentlyContinue)) { throw 'node not found: install Node.js LTS first' }
if (-not (Get-Command npm -ErrorAction SilentlyContinue)) { throw 'npm not found: install Node.js LTS first' }

$Installed = Join-Path $Prefix "node_modules\$Pkg\package.json"
$have = $null
if (Test-Path $Installed) { $have = (Get-Content $Installed -Raw | ConvertFrom-Json).version }

if ($have -eq $Version) {
    Write-Host "$Pkg $Version is already installed in $Prefix"
} else {
    New-Item -ItemType Directory -Force $Prefix | Out-Null
    # Start from the repo's lockfile, so the whole dependency tree is the pinned one.
    foreach ($f in 'package.json', 'package-lock.json') {
        $src = Join-Path $LockDir $f
        if (Test-Path $src) { Copy-Item $src (Join-Path $Prefix $f) -Force }
    }
    Write-Host "Installing $Pkg@$Version into $Prefix"
    & npm install --prefix $Prefix --save-exact --no-fund --no-audit "$Pkg@$Version"
    if ($LASTEXITCODE -ne 0) { throw "npm install failed ($LASTEXITCODE)" }
    # Keep the lockfile in the repo (reviewable; the next install uses it).
    New-Item -ItemType Directory -Force $LockDir | Out-Null
    foreach ($f in 'package.json', 'package-lock.json') {
        Copy-Item (Join-Path $Prefix $f) (Join-Path $LockDir $f) -Force
    }
}

$meta = Get-Content $Installed -Raw | ConvertFrom-Json
$bin = $meta.bin
if ($bin -is [string]) { $rel = $bin } else { $rel = ($bin.PSObject.Properties | Select-Object -First 1).Value }
$Entry = Join-Path (Split-Path $Installed) $rel
if (-not (Test-Path $Entry)) { throw "entry not found: $Entry" }
Write-Host "entry: $((Resolve-Path $Entry).Path)"
