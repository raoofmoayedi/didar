param(
    [string[]]$Tests = @(),
    [ValidateRange(0, 100)] [int]$Durations = 0
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
Push-Location -LiteralPath $projectRoot
try {
    $pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $pythonPath)) { throw 'Create .venv with uv sync --frozen first.' }
    & $pythonPath manage.py check
    if ($LASTEXITCODE -ne 0) { throw 'Django system checks failed.' }
    & $pythonPath manage.py makemigrations --check --dry-run
    if ($LASTEXITCODE -ne 0) { throw 'Uncommitted model changes need a migration.' }
    & $pythonPath -m ruff check .
    if ($LASTEXITCODE -ne 0) { throw 'Lint failed.' }
    $pytestArgs = @('-m', 'pytest', '-q')
    if ($Durations -gt 0) { $pytestArgs += "--durations=$Durations" }
    if ($Tests.Count -gt 0) { $pytestArgs += $Tests }
    & $pythonPath @pytestArgs
    if ($LASTEXITCODE -ne 0) { throw 'Tests failed.' }
}
finally {
    Pop-Location
}
