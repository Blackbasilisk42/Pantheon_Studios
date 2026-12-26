param(
    [switch]$NoWindow
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Python = (Get-Command python -ErrorAction Stop).Source

Push-Location $Root
try {
    if ($NoWindow) {
        Start-Process -FilePath $Python `
            -ArgumentList @("scripts/hub_service.py") `
            -WorkingDirectory $Root `
            -WindowStyle Hidden `
            -PassThru | Out-Null
    } else {
        & $Python "scripts/hub_service.py"
        if ($LASTEXITCODE -ne 0) {
            throw "CryptoCom hub service exited with code $LASTEXITCODE."
        }
    }
} finally {
    Pop-Location
}
