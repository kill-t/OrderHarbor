$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    docker compose stop
    if ($LASTEXITCODE -ne 0) { throw 'OrderHarbor shutdown failed.' }
} finally {
    Pop-Location
}
