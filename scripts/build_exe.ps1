#requires -Version 5.1
<#
.SYNOPSIS
    Build a standalone Windows executable (GameLingo.exe) with all caches/artifacts inside the project directory.
.PARAMETER OneFile
    Produce a single-file dist\GameLingo.exe instead of a faster-starting folder dist\GameLingo\GameLingo.exe.
#>
param(
    [switch]$OneFile
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Py = Join-Path $Root '.venv\Scripts\python.exe'
$WorkDir = Join-Path $Root 'build'
$DistDir = Join-Path $Root 'dist'
$CacheDir = Join-Path $Root '.pyinstaller-cache'
$TmpDir = Join-Path $Root '.tmp'

if (-not (Test-Path $Py)) {
    throw "Virtual environment not found. Run scripts\setup_env.ps1 first."
}

New-Item -ItemType Directory -Force -Path $WorkDir, $DistDir, $CacheDir, $TmpDir | Out-Null
$env:PYINSTALLER_CONFIG_DIR = $CacheDir
$env:TEMP = $TmpDir
$env:TMP = $TmpDir

$AssetsData = (Join-Path $Root 'gamelingo\assets') + ';gamelingo/assets'

$ArgsList = @(
    '-m', 'PyInstaller',
    '--noconfirm',
    '--clean',
    '--windowed',
    '--name', 'GameLingo',
    '--distpath', $DistDir,
    '--workpath', $WorkDir,
    '--specpath', $WorkDir,
    '--collect-all', 'pyaudiowpatch',
    '--collect-all', 'websockets',
    '--collect-binaries', 'onnxruntime',
    '--add-data', $AssetsData,
    (Join-Path $Root 'main.py')
)

if ($OneFile) {
    $ArgsList = @(
        '-m', 'PyInstaller',
        '--noconfirm',
        '--clean',
        '--windowed',
        '--onefile',
        '--name', 'GameLingo',
        '--distpath', $DistDir,
        '--workpath', $WorkDir,
        '--specpath', $WorkDir,
        '--collect-all', 'pyaudiowpatch',
        '--collect-all', 'websockets',
        '--collect-binaries', 'onnxruntime',
        '--add-data', $AssetsData,
        (Join-Path $Root 'main.py')
    )
}

Push-Location $Root
try {
    & $Py @ArgsList
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} finally {
    Pop-Location
}

if ($OneFile) {
    $OutExe = Join-Path $DistDir 'GameLingo.exe'
} else {
    $OutExe = Join-Path $DistDir 'GameLingo\GameLingo.exe'
}

if (-not (Test-Path $OutExe)) {
    throw "Expected executable not found: $OutExe"
}

$Hash = (Get-FileHash -Path $OutExe -Algorithm SHA256).Hash.ToLower()
Write-Host "[GameLingo] Build succeeded: $OutExe"
Write-Host "[GameLingo] SHA-256: $Hash"
