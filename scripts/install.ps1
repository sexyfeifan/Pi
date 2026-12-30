param([ValidateSet('standalone','thunder','motrix','both')][string]$Mode)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
if (Test-Path .env) {
    $line = Get-Content .env | Where-Object { $_ -match '^PI_MODE=' }
    if (@($line).Count -ne 1) { throw 'Expected one PI_MODE entry in .env.' }
    $saved = $line.Substring(8).Trim()
    if ($saved -notin @('standalone','thunder','motrix','both')) { throw 'Invalid PI_MODE in .env.' }
    if ($Mode -and $Mode -ne $saved) { throw 'Mode differs from .env. See docs/INSTALL.md before switching.' }
    $Mode = $saved
} else {
    if (!$Mode) { $Mode = 'standalone' }
    $cfg = [IO.File]::ReadAllText((Resolve-Path .env.example).Path).Replace('PI_MODE=standalone', "PI_MODE=$Mode")
    $file = [IO.File]::Open((Join-Path $PWD '.env'), [IO.FileMode]::CreateNew)
    try {
        $bytes = [Text.Encoding]::UTF8.GetBytes($cfg)
        $file.Write($bytes, 0, $bytes.Length)
    } finally { $file.Dispose() }
}
$env:PI_MODE = $Mode
$env:COMPOSE_PROFILES = $Mode
docker compose config --quiet
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
if ($Mode -ne 'standalone') {
    docker compose run --rm --no-deps init-volumes
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
docker compose up -d
exit $LASTEXITCODE
