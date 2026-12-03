# Offline orchestration tests. No native Docker or production connection here.
$ErrorActionPreference = 'Stop'
$env:DOCKER_HOST = ''
$script:commands = @()
$script:pipe = 'npipe:////./pipe/dockerDesktopLinuxEngine'
function docker {
    $command = $args -join ' '; $script:commands += $command
    $global:LASTEXITCODE = 0
    if ($args[0] -eq 'context') { return $script:pipe }
    if ($args[0] -eq 'info') { return 'linux' }
    if ($command -match 'run --rm' -and $script:fail) { $global:LASTEXITCODE = 1 }
}
$preflight = Join-Path $PSScriptRoot '../windows/Preflight.ps1'
& $preflight
if (($commands -match ' up -d') -or !($commands -match 'run --rm --no-deps -T preflight')) { throw 'Preflight isolation failed' }
& $preflight -StartPaperDesk
if (!($commands -match ' up -d')) { throw 'Explicit start was ignored' }
$script:commands = @(); $script:fail = $true
try { & $preflight -StartPaperDesk; throw 'missing failure' } catch { if ($_.Exception.Message -notmatch '^Preflight failed') { throw } }
if ($commands -match ' up -d') { throw 'Started after failed preflight' }
$script:commands = @(); $script:pipe = 'ssh://elsewhere'
try { & $preflight -StartPaperDesk; throw 'missing failure' } catch { if ($_.Exception.Message -notmatch 'local Windows Docker') { throw } }
if ($commands -match ' build desk') { throw 'Built on remote context' }
Write-Host 'PASS: PowerShell local context, probe only, explicit start, failure gate'
