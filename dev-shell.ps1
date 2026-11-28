Set-Location $PSScriptRoot
$env:PATH = "$PSScriptRoot\.venv\Scripts;$env:PATH"
if (Test-Path -LiteralPath .env) {
    Get-Content -LiteralPath .env | ForEach-Object {
        if ($_ -match '^([A-Za-z_][A-Za-z0-9_]*)=(.*)$') {
            [Environment]::SetEnvironmentVariable($matches[1], $matches[2], 'Process')
        }
    }
}
Write-Host 'Python and .env loaded. With MySQL and Redis running, use python -m uvicorn orderharbor.main:app --host 127.0.0.1 --port 8080.'
