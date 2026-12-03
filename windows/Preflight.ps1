# Run on the PC with Docker Desktop in Linux container mode. No Railway CLI or account.
[CmdletBinding()]
param([switch]$StartPaperDesk)
$ErrorActionPreference = 'Stop'
$compose = Join-Path $PSScriptRoot 'compose.yaml'
# Do not accidentally run the book on a remote Docker daemon.
$localPipe = '^npipe:////\./pipe/[^/\\]+$'
if ($env:DOCKER_HOST -and $env:DOCKER_HOST -notmatch $localPipe) { throw 'Select a local Docker Desktop named pipe first.' }
$endpoint = docker context inspect --format '{{.Endpoints.docker.Host}}'
if ($LASTEXITCODE -ne 0 -or $endpoint -notmatch $localPipe) { throw 'A local Windows Docker Desktop context is required.' }
$os = docker info --format '{{.OSType}}'
if ($LASTEXITCODE -ne 0 -or $os -ne 'linux') { throw 'Start Docker Desktop using Linux containers.' }
docker compose -p sophia-local-v122 -f $compose build desk
if ($LASTEXITCODE -ne 0) { throw 'Local image build failed.' }
Write-Host 'Checking ETHUSDT USD-M klines, premiumIndex and fresh trade, mark and forming 4H streams from Docker...'
docker compose -p sophia-local-v122 -f $compose run --rm --no-deps -T preflight
if ($LASTEXITCODE -ne 0) { throw 'Preflight failed. No new desk started. Do not work around a restriction.' }
if ($StartPaperDesk) {
    docker compose -p sophia-local-v122 -f $compose up -d --no-build --wait --wait-timeout 90 desk
    if ($LASTEXITCODE -ne 0) { throw 'Check docker compose ps and the local desk logs.' }
    Write-Host 'Local paper desk: http://localhost:8080/dashboard (see README for local sign-in).'
} else {
    Write-Host 'Preflight only; no ledger mounted, no desk started. To start the independent paper simulation, run again with -StartPaperDesk.'
}
