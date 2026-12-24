param([switch]$VerifyOnly)
$ErrorActionPreference = 'Stop'
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    docker info --format '{{.ServerVersion}}'
    if ($LASTEXITCODE -ne 0) {throw 'Start Docker Desktop in Linux container mode.'}
    if (-not (Test-Path -LiteralPath '.env')) {
        if ($VerifyOnly) { throw 'Missing .env' }
        $random = [System.Security.Cryptography.RandomNumberGenerator]::Create()
        try {
            $bytes = New-Object byte[] 32
            $random.GetBytes($bytes)
            $password = [BitConverter]::ToString($bytes).Replace('-', '').ToLowerInvariant()
            $file = New-Item -ItemType File -Path '.env' -Value ("POSTGRES_PASSWORD="+$password+[Environment]::NewLine)
        } finally {
            $random.Dispose()
        }
    }
    & "$PSScriptRoot/models.ps1" -Destination (Join-Path (Get-Location) '.local/models') -IncludeOcr -VerifyOnly:$VerifyOnly
    docker compose config --quiet
    if ($LASTEXITCODE -ne 0) {throw 'Invalid compose configuration.'}
    if (-not $VerifyOnly) {
        docker compose build api web
        if ($LASTEXITCODE -ne 0) { throw 'Image build failed.' }
        docker compose up -d --no-build --wait --wait-timeout 360
        if ($LASTEXITCODE -ne 0) { throw 'Compose services not ready.' }
    }
    $url = 'http://127.0.0.1:5177'
    $state = Invoke-RestMethod -Uri "$url/api/v1/health" -TimeoutSec 60
    if ($state.status -ne 'ok' -or $state.models.embedding -notlike 'multilingual-e5-small/*' -or $state.models.rerank -notlike 'bge-reranker-base/*') {
        throw 'Check local weights and service health.'
    }
    docker compose ps
    Write-Output "KnowFlow $url ($($state.generation))"
} finally {
    Pop-Location
}
