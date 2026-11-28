param(
    [int]$Port = 8000,
    [switch]$Demo,
    [switch]$SkipSeed,
    [switch]$NoDemoUser,
    [switch]$SkipTraining,
    [switch]$ForceDemoTraining,
    [switch]$SkipAutoCrawl,
    [switch]$SkipDiscovery,
    [switch]$LocalLLM,
    [ValidateRange(1, 65535)]
    [int]$LocalLLMPort = 11434
)

$ErrorActionPreference = 'Stop'
if ($ForceDemoTraining -and -not $Demo) {
    throw '-ForceDemoTraining requires explicit -Demo mode in an isolated demo database.'
}
$env:CATALOG_DEMO_ENABLED = if ($Demo) { '1' } else { '0' }
$projectRoot = Split-Path -Parent $PSScriptRoot
Push-Location -LiteralPath $projectRoot
try {
    if ($LocalLLM) {
        & (Join-Path $PSScriptRoot 'start_local_llm.ps1') -Port $LocalLLMPort
        $env:LLM_PROVIDER = 'llama_cpp'
        $env:LLM_BASE_URL = "http://127.0.0.1:$LocalLLMPort"
        $env:LLM_MODEL = 'qwen3:4b'
        $env:LLM_RESPONSE_FORMAT = 'json_schema'
        $env:LLM_LOCAL_TIMEOUT = '180'
        Write-Host 'Local LLM is available only for explicitly invoked diagnostics; matching is model-free.'
    }
    $pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $pythonPath)) {
        $uvPath = Join-Path (Split-Path -Parent $projectRoot) '.tools\uv\uv.exe'
        if (-not (Test-Path -LiteralPath $uvPath)) {
            $uvCommand = Get-Command uv -ErrorAction SilentlyContinue
            if (-not $uvCommand) {
                throw 'Install uv, or restore ../.tools/uv/uv.exe, then run uv sync --frozen.'
            }
            $uvPath = $uvCommand.Source
        }
        & $uvPath sync --frozen
        if ($LASTEXITCODE -ne 0) { throw 'Dependency synchronization failed.' }
    }
    & $pythonPath manage.py migrate --noinput
    if ($LASTEXITCODE -ne 0) { throw 'Database migration failed.' }
    if (-not $Demo) {
        & $pythonPath manage.py activate_live
        if ($LASTEXITCODE -ne 0) { throw 'Live catalog initialization failed.' }
    }
    if ($Demo -and -not $SkipSeed) {
        $seedArguments = @('manage.py', 'seed_demo')
        if (-not $NoDemoUser) { $seedArguments += '--demo-user' }
        & $pythonPath @seedArguments
        if ($LASTEXITCODE -ne 0) { throw 'Demo seeding failed.' }
    }
    $modelPath = Join-Path $projectRoot 'data\matching_model.joblib'
    if (-not $SkipTraining) {
        if ($Demo) {
            if ($ForceDemoTraining -or -not (Test-Path -LiteralPath $modelPath)) {
                & $pythonPath manage.py train_matcher --synthetic
                if ($LASTEXITCODE -ne 0) { throw 'Synthetic demonstration model training failed.' }
            }
            if (Test-Path -LiteralPath $modelPath) {
                & $pythonPath manage.py evaluate_matcher
                if ($LASTEXITCODE -ne 0) {
                    throw 'Existing model is incompatible or invalid. Retrain using your labeled data, or use -SkipTraining to run with human review fallback.'
                }
            }
        }
        else {
            $matcherJson = & $pythonPath manage.py matcher_status
            if ($LASTEXITCODE -ne 0) { throw 'Matcher status inspection failed.' }
            $matcherStatus = ($matcherJson -join "`n") | ConvertFrom-Json
            if ($matcherStatus.live_ml_eligible) {
                Write-Host $matcherStatus.message
            }
            else {
                Write-Warning "Matcher status: $($matcherStatus.status). $($matcherStatus.message)"
                Write-Warning 'Continuing with deterministic identity rules and human review.'
            }
        }
    }
    Write-Host "Local site: http://127.0.0.1:$Port/"
    if (-not $SkipAutoCrawl) {
        $crawlArguments = if ($SkipDiscovery) { @('-u', 'manage.py', 'run_site_crawls', '--all-configured') } else { @('-u', 'manage.py', 'auto_crawl') }
        $crawlProcess = Start-Process -FilePath $pythonPath -ArgumentList $crawlArguments -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $projectRoot 'data\auto-crawl.log') -RedirectStandardError (Join-Path $projectRoot 'data\auto-crawl-errors.log')
    }
    & $pythonPath manage.py runserver "127.0.0.1:$Port"
    if ($LASTEXITCODE -ne 0) { throw 'Development server exited with an error.' }
}
finally {
    if ($crawlProcess -and -not $crawlProcess.HasExited) {
        Stop-Process -Id $crawlProcess.Id -ErrorAction SilentlyContinue
    }
    Pop-Location
}
