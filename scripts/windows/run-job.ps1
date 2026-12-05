# Run the offline, lock-protected dual report explicitly.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('pre_market', 'post_market')][string]$Job,
    [Parameter(Mandatory)][string]$SessionDate,
    [Parameter(Mandatory)][string]$Cutoff,
    [Parameter(Mandatory)][string]$RunId,
    [Parameter(Mandatory)][string]$ReportId,
    [string]$ScheduledFor,
    [switch]$IncludeSynthetic,
    [switch]$RetrospectiveCatchup,
    [string]$RepositoryRoot = ''
)
$ErrorActionPreference = 'Stop'
if (-not $PSBoundParameters.ContainsKey('RepositoryRoot')) {
    $RepositoryRoot = Join-Path $PSScriptRoot '../..'
} elseif ([string]::IsNullOrWhiteSpace($RepositoryRoot)) {
    throw 'Use a local repository root.'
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
$command = @(
    '-X', 'utf8', '-m', 'market_intel', 'ops-run-dual-brief',
    '--workspace', (Join-Path $root 'data/live'),
    '--archive-dir', (Join-Path $root 'out/dual-reports'),
    '--job', $Job, '--session-date', $SessionDate, '--cutoff', $Cutoff,
    '--run-id', $RunId, '--report-id', $ReportId
)
if ($PSBoundParameters.ContainsKey('ScheduledFor')) { $command += @('--scheduled-for', $ScheduledFor) }
if ($IncludeSynthetic) { $command += '--include-synthetic' }
if ($RetrospectiveCatchup) { $command += '--retrospective-catchup' }

$oldPythonPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = Join-Path $root 'src'
    Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
    & $python @command
    $result = $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $oldPythonPath
}
exit $result
