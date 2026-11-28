# Local CPU inference (Qwen3 4B)

Didar retains a locally hosted language model for explicitly invoked, independent evidence diagnostics. Normal product matching, unknown-label review and scheduled crawling do not use it. Both the Ollama provider and the llama.cpp provider use the same existing evidence validators. The llama.cpp bridge is useful on Windows when the standalone Ollama download is unavailable. It does not require an API key.

## Windows runtime

The bridge uses Node.js 22, `node-llama-cpp` 3.8.0 and its matching Windows x64 CPU binary. Version 3.8.0 is pinned because the 3.22.4 CPU binding terminated during initialization on the development PC. This pin follows an [upstream Windows CPU compatibility report](https://github.com/withcatai/node-llama-cpp/issues/554). Store the runtime and model inside `.runtime`, which is excluded from Git. They are not Django dependencies.

1. Download a Windows x64 Node.js 22 ZIP from [the official Node.js downloads](https://nodejs.org/dist/latest-v22.x/), verify it using that directory's `SHASUMS256.txt`, and extract its `node-v*-win-x64` directory into `.runtime/llama-cpp`.
2. Install the CPU runtime from the official npm registry. The optional accelerator packages and install scripts are omitted. The server also explicitly selects `gpu: false` when loading the library and zero GPU layers when loading the model.

```powershell
$runtime = (Resolve-Path '.runtime/llama-cpp').Path
$nodeRoot = Get-ChildItem -LiteralPath $runtime -Directory -Filter 'node-v*-win-x64' | Select-Object -First 1
$env:NODE_LLAMA_CPP_SKIP_DOWNLOAD = 'true'
& (Join-Path $nodeRoot.FullName 'npm.cmd') install --prefix $runtime --omit=optional --ignore-scripts --no-audit --no-fund --save-exact 'node-llama-cpp@3.8.0' '@node-llama-cpp/win-x64@3.8.0'
```

3. Download the Qwen3 4B quantized GGUF specified by the [official model registry manifest](https://registry.ollama.ai/v2/library/qwen3/manifests/4b). The launch script expects its exact verified content (2,497,280,480 bytes / approximately 2.5 GB).

```powershell
New-Item -ItemType Directory -Path '.runtime/ollama' -Force | Out-Null
curl.exe --fail --location --output '.runtime/ollama/qwen3-4b.gguf' 'https://registry.ollama.ai/v2/library/qwen3/blobs/sha256:3e4cb14174460404e7a233e531675303b2fbf7749c02f91864fe311ab6344e4f'
Get-FileHash -LiteralPath '.runtime/ollama/qwen3-4b.gguf' -Algorithm SHA256
```

The expected SHA-256 is `3e4cb14174460404e7a233e531675303b2fbf7749c02f91864fe311ab6344e4f`. The launcher verifies both size and hash before starting the runtime.

## Start and configure Didar

From the project root, start the local service with:

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\start_local_llm.ps1
Invoke-RestMethod 'http://127.0.0.1:11434/health'
```

The ready health response reports model `qwen3:4b`, processor `CPU`, and whether inference is currently busy. The service binds only to `127.0.0.1`, uses four CPU threads by default, and handles one inference at a time. The launcher can set a different loopback port with `-Port` and thread count with `-Threads`. Runtime logs are in `.runtime/llama-cpp/server.stdout.log` and `server.stderr.log`.

The development script can start both the bridge and the site with the correct environment:

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\dev.ps1 -LocalLLM
```

Add `-SkipAutoCrawl` when you only want the development site without starting automatic crawling. A separately launched Django or Celery process needs these variables in its own environment:

```powershell
$env:LLM_PROVIDER = 'llama_cpp'
$env:LLM_BASE_URL = 'http://127.0.0.1:11434'
$env:LLM_MODEL = 'qwen3:4b'
$env:LLM_RESPONSE_FORMAT = 'json_schema'
$env:LLM_LOCAL_TIMEOUT = '180'
python manage.py analyze_catalog_llm --limit 10
```

The inference endpoint supports the diagnostic chat request used by Didar with only text system and user messages. It applies a JSON schema grammar, disables Qwen thinking, limits context to 8192 tokens and output to 1500 tokens, rejects GPU options, and aborts generation if the connection closes or the configured deadline expires. The server returns HTTP 429 while busy. A complete JSON response is still checked by the existing Python identity evidence validators. An unavailable service or rejected response affects only the independent diagnostic, not product memberships or scheduled matching.

## Smoke test

Once the service is ready, this request tests a Persian attribute with structured JSON output on CPU.

```powershell
$request = @{
    model = 'qwen3:4b'
    messages = @(
        @{role = 'system'; content = 'Extract the explicit storage capacity in GB. Return JSON with storage_gb.'}
        @{role = 'user'; content = 'حافظه داخلی: ۲۵۶ گیگابایت'}
    )
    format = @{
        type = 'object'
        properties = @{storage_gb = @{type = 'integer'}}
        required = @('storage_gb')
        additionalProperties = $false
    }
    options = @{temperature = 0; num_gpu = 0; num_ctx = 8192; num_predict = 64}
    think = $false
    stream = $false
}
Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/chat' -Method Post -ContentType 'application/json; charset=utf-8' -Body ($request | ConvertTo-Json -Depth 10) -TimeoutSec 180
```

Check that `done` is true, `done_reason` is `stop`, and `message.content` is a JSON object with `storage_gb` equal to 256. Token counts are also returned. This checks the inference connection and a single extraction example. Product matching quality requires evaluating the actual catalog against verified identity evidence.

The bridge's HTTP and schema regression tests can run without model weights:

```powershell
node --test scripts/local_llm_server.test.mjs
```

## Connecting a deployed worker

The listener is local to the inference machine. A process on the VPS that explicitly requests a diagnostic needs a private authenticated link that terminates on its own loopback interface, including when containerized. The VPS must be reachable and that connection must be established before the diagnostic can use this model. Keeping the bridge on loopback avoids exposing an unauthenticated inference port to the Internet. If the laptop sleeps or the link drops, ordinary matching is unaffected.

References: [CPU runtime options](https://node-llama-cpp.withcat.ai/api/type-aliases/LlamaOptions), [Qwen chat wrapper](https://node-llama-cpp.withcat.ai/api/classes/QwenChatWrapper), [JSON schema grammar](https://node-llama-cpp.withcat.ai/guide/grammar).
