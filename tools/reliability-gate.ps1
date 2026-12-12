param([string]$Python = 'python', [switch]$SkipBuild)
$ErrorActionPreference = 'Stop'
function Check-Exit([string]$stage) { if ($LASTEXITCODE) { throw "$stage failed ($LASTEXITCODE)" } }
& "$PSScriptRoot/start-local.ps1" -Python $Python -SkipBuild:$SkipBuild
& $Python "$PSScriptRoot/migration-check.py"
Check-Exit 'DynamoDB migrations'
& $Python "$PSScriptRoot/postgres-migration-check.py"
Check-Exit 'PostgreSQL migrations'
$integrationOutput = & $Python "$PSScriptRoot/integration-check.py" --verify-restart
$integrationOutput | ForEach-Object { Write-Host $_ }
Check-Exit 'End-to-end workflows'
$fixture = [regex]::Match(($integrationOutput -join "`n"), 'sku=(\S+)')
if (-not $fixture.Success) { throw 'Integration check did not return its fixture SKU' }
& $Python "$PSScriptRoot/communication-check.py"
Check-Exit 'Failure injection'
& $Python "$PSScriptRoot/boundary-check.py" --sku ($fixture.Groups[1].Value)
Check-Exit 'Boundary contracts'
Write-Host 'Reliability gate passed.'
