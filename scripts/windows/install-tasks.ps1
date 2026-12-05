# Default -DryRun prints review commands. Explicit -Apply registers disabled tasks.
[CmdletBinding(DefaultParameterSetName = 'DryRun')]
param(
    [Parameter(ParameterSetName = 'DryRun')][switch]$DryRun,
    [Parameter(Mandatory, ParameterSetName = 'Apply')][switch]$Apply,
    [string]$RepositoryRoot = ''
)
$ErrorActionPreference = 'Stop'
if (-not $PSBoundParameters.ContainsKey('RepositoryRoot')) {
    $RepositoryRoot = Join-Path $PSScriptRoot '../..'
} elseif ([string]::IsNullOrWhiteSpace($RepositoryRoot)) {
    throw 'Use a local repository root.'
}
if (-not $Apply) { $DryRun = $true }

if ($DryRun) {
    foreach ($job in @('pre_market', 'post_market')) {
        $xml = Join-Path $PSScriptRoot ($job + '.xml')
        Write-Output ('schtasks.exe /Create /TN "market_intel_{0}" /XML "{1}"' -f $job, $xml)
    }
    return
}

$python = $env:MARKET_INTEL_PYTHON
if ([string]::IsNullOrWhiteSpace($python) -or -not [IO.Path]::IsPathRooted($python) -or
    $python.StartsWith('\\') -or $python.StartsWith('//') -or
    -not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Set MARKET_INTEL_PYTHON to a verified local Python executable.'
}
if ($RepositoryRoot.StartsWith('\\') -or $RepositoryRoot.StartsWith('//')) {
    throw 'Use a local repository root.'
}
$root = (Resolve-Path -LiteralPath $RepositoryRoot).Path
$oldPythonPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = Join-Path $root 'src'
    Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
    & $python -X utf8 -m market_intel ops-windows-templates --action verify --dir $PSScriptRoot | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'The disabled Windows templates did not pass validation.' }
} finally {
    $env:PYTHONPATH = $oldPythonPath
}
foreach ($job in @('pre_market', 'post_market')) {
    $name = 'market_intel_' + $job
    $xml = Join-Path $PSScriptRoot ($job + '.xml')
    & schtasks.exe /Create /TN $name /XML $xml
    if ($LASTEXITCODE -ne 0) { throw 'The scheduled task registration did not complete.' }
}
