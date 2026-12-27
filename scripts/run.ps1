#requires -Version 5.1
<#
.SYNOPSIS
    Launch GameLingo GUI using the local virtual environment.
#>
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$PyW = Join-Path $Root '.venv\Scripts\pythonw.exe'
$Py = Join-Path $Root '.venv\Scripts\python.exe'

if (Test-Path $PyW) {
    Start-Process -FilePath $PyW -ArgumentList 'main.py' -WorkingDirectory $Root
} elseif (Test-Path $Py) {
    Push-Location $Root
    try {
        & $Py 'main.py'
    } finally {
        Pop-Location
    }
} else {
    throw "Virtual environment not found. Run scripts\setup_env.ps1 first."
}
