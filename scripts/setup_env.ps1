#requires -Version 5.1
<#
.SYNOPSIS
    Create local .venv and install GameLingo dependencies inside the project directory (off C: drive).
#>
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$VenvDir = Join-Path $Root '.venv'
$PipCache = Join-Path $Root '.pip-cache'
$TmpDir = Join-Path $Root '.tmp'

New-Item -ItemType Directory -Force -Path $PipCache, $TmpDir | Out-Null
$env:PIP_CACHE_DIR = $PipCache
$env:TEMP = $TmpDir
$env:TMP = $TmpDir

if (-not (Test-Path (Join-Path $VenvDir 'Scripts\python.exe'))) {
    Write-Host "[GameLingo] Creating virtual environment at $VenvDir ..."
    py -3.14 -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) {
        py -3 -m venv $VenvDir
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
}

$Py = Join-Path $VenvDir 'Scripts\python.exe'
& $Py -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

& $Py -m pip install -r (Join-Path $Root 'requirements-build.txt')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[GameLingo] Environment ready: $Py"
