$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    docker compose up -d --build --wait
    if ($LASTEXITCODE -ne 0) { throw 'OrderHarbor startup failed.' }
    docker compose port api 8080
} finally {
    Pop-Location
}
