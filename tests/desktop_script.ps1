# Offline orchestration tests. No native Docker or production connection here.
$ErrorActionPreference = 'Stop'
$env:DOCKER_HOST = ''
$global:desktopTestcommands = @()
$global:desktopTestpipe = 'npipe:////./pipe/dockerDesktopLinuxEngine'
function docker {
    $command = $args -join ' '; $global:desktopTestcommands += $command
    $global:LASTEXITCODE = 0
    if ($args[0] -eq 'context') { return $global:desktopTestpipe }
    if ($args[0] -eq 'info') { return 'linux' }
    if ($command -match 'run --rm' -and $global:desktopTestfail) { $global:LASTEXITCODE = 1 }
}
$preflight = Join-Path $PSScriptRoot '../windows/Preflight.ps1'
& $preflight
if (($global:desktopTestcommands -match ' up -d') -or !($global:desktopTestcommands -match 'run --rm --no-deps -T preflight')) { throw 'Preflight isolation failed' }
& $preflight -StartPaperDesk
if (!($global:desktopTestcommands -match ' up -d')) { throw 'Explicit start was ignored' }
$global:desktopTestcommands = @(); $global:desktopTestfail = $true
try { & $preflight -StartPaperDesk; throw 'missing failure' } catch { if ($_.Exception.Message -notmatch '^Preflight failed') { throw } }
if ($global:desktopTestcommands -match ' up -d') { throw 'Started after failed preflight' }
$global:desktopTestcommands = @(); $global:desktopTestpipe = 'ssh://elsewhere'
try { & $preflight -StartPaperDesk; throw 'missing failure' } catch { if ($_.Exception.Message -notmatch 'local Windows Docker') { throw } }
if ($global:desktopTestcommands -match ' build desk') { throw 'Built on remote context' }
Write-Host 'PASS: PowerShell local context, probe only, explicit start, failure gate'
