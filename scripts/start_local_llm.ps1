param(
    [ValidateRange(1, 65535)]
    [int]$Port = 11434,
    [ValidateRange(1, 8)]
    [int]$Threads = 4,
    [ValidateRange(5, 890)]
    [int]$InferenceTimeout = 170,
    [string]$RuntimeDir = (Join-Path $PSScriptRoot '..\.runtime\llama-cpp'),
    [string]$ModelPath = (Join-Path $PSScriptRoot '..\.runtime\ollama\qwen3-4b.gguf')
)

$ErrorActionPreference = 'Stop'
$runtime = (Resolve-Path -LiteralPath $RuntimeDir).Path
$model = (Resolve-Path -LiteralPath $ModelPath).Path
$endpoint = "http://127.0.0.1:$Port/health"

function Read-ModelHealth {
    try {
        Invoke-RestMethod -Uri $endpoint -TimeoutSec 2 -MaximumRedirection 0 -ErrorAction Stop
    } catch {
        $null
    }
}

function Confirm-ModelHealth($health) {
    $null -ne $health -and $health.status -eq 'ok' -and
    $health.model -eq 'qwen3:4b' -and $health.processor -eq 'CPU'
}

$health = Read-ModelHealth
if (Confirm-ModelHealth $health) {
    Write-Output "The local CPU model is already running at http://127.0.0.1:$Port"
    return
}
if ($null -ne $health) {
    throw "Port $Port is already in use by another HTTP service."
}

$node = Get-ChildItem -LiteralPath $runtime -Directory -Filter 'node-v*-win-x64' |
    Sort-Object LastWriteTime -Descending |
    ForEach-Object { Join-Path $_.FullName 'node.exe' } |
    Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } |
    Select-Object -First 1
if (-not $node) {
    throw "Portable Windows x64 Node.js was not found in $runtime."
}
if (-not (Test-Path -LiteralPath (Join-Path $runtime 'node_modules\node-llama-cpp\package.json'))) {
    throw 'Install the CPU-only node-llama-cpp runtime first (see docs/local-llm.md).'
}
if ((Get-Item -LiteralPath $model).Length -ne 2497280480 -or
    (Get-FileHash -LiteralPath $model -Algorithm SHA256).Hash -ne '3e4cb14174460404e7a233e531675303b2fbf7749c02f91864fe311ab6344e4f') {
    throw 'The local Qwen3 4B GGUF does not match the verified official model.'
}

Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'local_llm_server.mjs') -Destination (Join-Path $runtime 'server.mjs') -Force
$env:DIDAR_LLM_MODEL_PATH = $model
$env:DIDAR_LLM_PORT = "$Port"
$env:DIDAR_LLM_THREADS = "$Threads"
$env:DIDAR_LLM_TIMEOUT_SECONDS = "$InferenceTimeout"
$env:NODE_LLAMA_CPP_SKIP_DOWNLOAD = 'true'
$env:CUDA_VISIBLE_DEVICES = '-1'
$env:ROCR_VISIBLE_DEVICES = '-1'
$env:GGML_VK_VISIBLE_DEVICES = '-1'
$stdout = Join-Path $runtime 'server.stdout.log'
$stderr = Join-Path $runtime 'server.stderr.log'
$proc = Start-Process -FilePath $node -ArgumentList 'server.mjs' -WorkingDirectory $runtime -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr -PassThru

try {
    $deadline = (Get-Date).AddSeconds(120)
    do {
        $proc.Refresh()
        if ($proc.HasExited) {
            throw "Local inference process exited with code $($proc.ExitCode). See $stderr."
        }
        $health = Read-ModelHealth
        if (Confirm-ModelHealth $health) {
            Set-Content -LiteralPath (Join-Path $runtime 'server.pid') -Value $proc.Id -Encoding ASCII
            Write-Output "CPU-only model is ready: http://127.0.0.1:$Port (PID $($proc.Id))"
            $health | ConvertTo-Json -Compress
            return
        }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline)
    throw "Local inference process did not become ready in time. See $stderr."
} catch {
    if (-not $proc.HasExited) { Stop-Process -Id $proc.Id -ErrorAction SilentlyContinue }
    throw
}
