param(
    [switch]$PreflightOnly
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Test-VersionAtLeast([string]$Version, [int]$Major, [int]$Minor, [int]$Patch) {
    $clean = $Version.Trim().TrimStart('v','V')
    $match = [regex]::Match($clean, '^(\d+)\.(\d+)(?:\.(\d+))?')
    if (-not $match.Success) { return $false }
    $actualPatch = 0
    if ($match.Groups[3].Success) { $actualPatch = [int]$match.Groups[3].Value }
    $actual = [Version]::new([int]$match.Groups[1].Value, [int]$match.Groups[2].Value, $actualPatch)
    $required = [Version]::new($Major, $Minor, $Patch)
    return $actual -ge $required
}

function Resolve-BundledPython {
    $candidate = Join-Path $PSScriptRoot '..\host-runtime\python\python.exe'
    if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) {
        throw "Bundled Python runtime is missing from the immutable Plasma release: $candidate"
    }
    $resolved = (Resolve-Path -LiteralPath $candidate).Path
    $versionOutput = & $resolved --version 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "Bundled Python runtime failed version probe: $resolved"
    }
    $version = ([string]$versionOutput).Trim() -replace '^Python\s+', ''
    if (-not (Test-VersionAtLeast $version 3 11 0)) {
        throw "Bundled Python runtime is below the supported minimum 3.11: $version"
    }
    return $resolved
}

$basePython = Resolve-BundledPython
Write-Output "Plasma Manager bundled Python runtime: $basePython"
$releaseRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$python = Join-Path $releaseRoot 'manager-venv\Scripts\python.exe'
$marker = Join-Path $releaseRoot 'manager-venv\.plasma-wheel-lock'
if (-not (Test-Path -LiteralPath $python -PathType Leaf) -or
    -not (Test-Path -LiteralPath $marker -PathType Leaf)) {
    throw "Version-specific Manager offline environment is not prepared"
}
Write-Output "Plasma Manager installed venv: $python"
if ($PreflightOnly) { exit 0 }

$programDataRoot = Join-Path $env:ProgramData 'Plasma'
$configPath = Join-Path $programDataRoot 'config\manager.yaml'
if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) {
    throw "Manager config is missing: $configPath"
}

# Upgrade compatibility: older preserved manager.yaml files predate
# registry_state_path. Supply the product-owned ProgramData state path only as
# a fallback when the config omits the field. An explicit config value,
# including null, remains authoritative.
$env:PLASMA_MANAGER_REGISTRY_STATE_PATH_FALLBACK = Join-Path $programDataRoot 'state\manager-registry.json'

# Explicit durable Catalog store: no legacy Manifest/Qualification runtime fallback.
# A missing or unqualified database yields Selector HTTP 503 until provisioned.
if ([string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable('PLASMA_CATALOG_SQLITE_DB'))) {
    $env:PLASMA_CATALOG_SQLITE_DB = Join-Path $programDataRoot 'state\catalog.sqlite3'
}

$runtime = Join-Path $releaseRoot 'runtime\manager\run-manager.py'
if (-not (Test-Path -LiteralPath $env:PLASMA_CATALOG_SQLITE_DB)) {
    & $python -I -B $runtime --seed-catalog $env:PLASMA_CATALOG_SQLITE_DB
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
# Keep the immutable release clean for MSI uninstall, including Mock grandchildren.
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PLASMA_WINDOWS_MOCK_ROOT = Join-Path $programDataRoot 'mock-ppu'
& $python -I -B $runtime --config $configPath
exit $LASTEXITCODE
