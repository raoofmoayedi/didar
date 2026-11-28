// A local, CPU-only implementation of the chat endpoint used by matching/llm.py.
import { stat } from "node:fs/promises";
import { createServer } from "node:http";
import { availableParallelism } from "node:os";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

const MODEL_TAG = "qwen3:4b";
const CONTEXT_SIZE = 8192;
const MAX_PREDICT = 1500;
const MAX_BODY_BYTES = 256 * 1024;
const MAX_SCHEMA_BYTES = 16 * 1024;
const MAX_RESPONSE_CHARS = 40_000;
const HOST = "127.0.0.1";
const PRIMITIVE_TYPES = new Set(["string", "integer", "number", "boolean", "null"]);

class RequestError extends Error {
    constructor(status, message) {
        super(message);
        this.status = status;
    }
}

function isObject(value) {
    return value !== null && typeof value === "object" && !Array.isArray(value);
}

function allowKeys(value, allowed) {
    return isObject(value) && Object.keys(value).every((key) => allowed.includes(key));
}

// The application uses objects with all fields required, primitive types, enums
// and arrays. Compile that subset only. node-llama-cpp requires all declared
// object properties and supports primitive type unions directly.
function normalizeSchema(schema, depth = 0) {
    if (depth > 8 || !isObject(schema)) {
        throw new RequestError(400, "Unsupported JSON schema.");
    }
    if (schema.type === "object") {
        if (!allowKeys(schema, ["type", "properties", "required", "additionalProperties"])
            || !isObject(schema.properties) || schema.additionalProperties !== false) {
            throw new RequestError(400, "Object schema must declare its fields.");
        }
        const names = Object.keys(schema.properties);
        if (!Array.isArray(schema.required) || names.length > 32
            || schema.required.length !== names.length
            || new Set(schema.required).size !== names.length
            || !names.every((name) => schema.required.includes(name) && /^[a-zA-Z_][\w-]{0,79}$/.test(name))) {
            throw new RequestError(400, "Unsupported required fields.");
        }
        return {
            type: "object",
            properties: Object.fromEntries(names.map((name) => [name, normalizeSchema(schema.properties[name], depth + 1)])),
            additionalProperties: false,
        };
    }
    if (schema.type === "array") {
        if (!allowKeys(schema, ["type", "items"]) || !isObject(schema.items)) {
            throw new RequestError(400, "Array schema must declare its items.");
        }
        return { type: "array", items: normalizeSchema(schema.items, depth + 1) };
    }
    if (schema.enum !== undefined) {
        if (!allowKeys(schema, ["type", "enum"]) || schema.type !== "string"
            || !Array.isArray(schema.enum) || schema.enum.length < 1 || schema.enum.length > 20
            || !schema.enum.every((value) => typeof value === "string" && value.length <= 100)) {
            throw new RequestError(400, "Unsupported enum schema.");
        }
        return { enum: schema.enum };
    }
    if (!allowKeys(schema, ["type"])) {
        throw new RequestError(400, "Unsupported JSON schema keyword.");
    }
    const types = Array.isArray(schema.type) ? schema.type : [schema.type];
    if (types.length < 1 || types.length > 5 || !types.every((type) => PRIMITIVE_TYPES.has(type))) {
        throw new RequestError(400, "Unsupported JSON schema type.");
    }
    return { type: schema.type };
}

export function parseChatRequest(body) {
    if (!allowKeys(body, ["model", "messages", "format", "options", "think", "stream"])
        || body.model !== MODEL_TAG || body.stream !== false || body.think !== false) {
        throw new RequestError(400, "Use the local model with stream=false and think=false.");
    }
    if (!Array.isArray(body.messages) || body.messages.length !== 2
        || !body.messages.every((message, index) => allowKeys(message, ["role", "content"])
            && message.role === (index === 0 ? "system" : "user")
            && typeof message.content === "string" && message.content.trim())) {
        throw new RequestError(400, "Provide one system message and one text user message.");
    }
    const options = body.options ?? {};
    if (!allowKeys(options, ["temperature", "num_gpu", "num_predict", "num_ctx"])
        || (options.num_gpu !== undefined && options.num_gpu !== 0)
        || (options.temperature !== undefined && options.temperature !== 0)) {
        throw new RequestError(400, "Only CPU inference with temperature zero is supported.");
    }
    const maxTokens = options.num_predict ?? MAX_PREDICT;
    const contextSize = options.num_ctx ?? CONTEXT_SIZE;
    if (!Number.isInteger(maxTokens) || maxTokens < 1 || maxTokens > MAX_PREDICT
        || !Number.isInteger(contextSize) || contextSize < 256 || contextSize > CONTEXT_SIZE
        || maxTokens + 64 >= contextSize) {
        throw new RequestError(400, "Invalid context or generation token limit.");
    }
    let schema = null;
    if (body.format !== "json") {
        if (!isObject(body.format) || body.format.type !== "object"
            || Buffer.byteLength(JSON.stringify(body.format)) > MAX_SCHEMA_BYTES) {
            throw new RequestError(400, "Provide a bounded object JSON schema or format=json.");
        }
        schema = normalizeSchema(body.format);
    }
    return {
        system: body.messages[0].content,
        user: body.messages[1].content,
        maxTokens,
        contextSize,
        schema,
    };
}

async function readBody(request) {
    if (Number(request.headers["content-length"]) > MAX_BODY_BYTES) {
        throw new RequestError(413, "Request body too large.");
    }
    const chunks = [];
    let bytes = 0;
    for await (const chunk of request) {
        bytes += chunk.length;
        if (bytes > MAX_BODY_BYTES) {
            throw new RequestError(413, "Request body too large.");
        }
        chunks.push(chunk);
    }
    try {
        return JSON.parse(Buffer.concat(chunks).toString("utf8"));
    } catch {
        throw new RequestError(400, "Malformed JSON.");
    }
}

function sendJson(response, status, data) {
    if (response.destroyed || response.writableEnded) return;
    const body = JSON.stringify(data);
    response.writeHead(status, {
        "Content-Type": "application/json; charset=utf-8",
        "Content-Length": Buffer.byteLength(body),
        "Cache-Control": "no-store",
    });
    response.end(body);
}

export function createLocalServer(infer, { timeoutSeconds = 170 } = {}) {
    let busy = false;
    const server = createServer(async (request, response) => {
        if (request.headers.origin) {
            sendJson(response, 403, { error: "Browser-origin requests are unsupported." });
            return;
        }
        if (request.method === "GET" && request.url === "/health") {
            sendJson(response, 200, { status: "ok", model: MODEL_TAG, processor: "CPU", busy });
            return;
        }
        if (request.method !== "POST" || request.url !== "/api/chat") {
            sendJson(response, 404, { error: "Unknown endpoint." });
            return;
        }
        if (request.headers["content-type"]?.split(";")[0].trim() !== "application/json") {
            sendJson(response, 415, { error: "Use application/json." });
            return;
        }
        if (busy) {
            sendJson(response, 429, { error: "The CPU is busy with another inference." });
            return;
        }
        busy = true;
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), timeoutSeconds * 1000);
        response.once("close", () => {
            if (!response.writableEnded) controller.abort();
        });
        try {
            const chat = parseChatRequest(await readBody(request));
            if (controller.signal.aborted) throw new RequestError(408, "Request deadline elapsed.");
            const result = await infer(chat, controller.signal);
            if (typeof result.content !== "string" || result.content.length > MAX_RESPONSE_CHARS
                || !isObject(JSON.parse(result.content))) {
                throw new Error("The model did not produce a bounded JSON object.");
            }
            sendJson(response, 200, {
                model: MODEL_TAG,
                message: { role: "assistant", content: result.content },
                done: true,
                done_reason: result.doneReason,
                prompt_eval_count: result.promptTokens,
                eval_count: result.outputTokens,
            });
        } catch (error) {
            const status = error instanceof RequestError ? error.status : controller.signal.aborted ? 504 : 500;
            if (status === 500) console.error("Local inference failed:", error.name);
            sendJson(response, status, {
                error: error instanceof RequestError ? error.message : status === 504 ? "Inference deadline elapsed." : "Local inference failed.",
            });
        } finally {
            clearTimeout(timer);
            busy = false;
        }
    });
    server.headersTimeout = 10_000;
    server.requestTimeout = 15_000;
    return server;
}

function envInteger(name, defaultValue, minimum, maximum) {
    const raw = process.env[name];
    const value = raw === undefined ? defaultValue : Number(raw);
    if (!Number.isInteger(value) || value < minimum || value > maximum) {
        throw new Error(`${name} must be an integer from ${minimum} to ${maximum}.`);
    }
    return value;
}

async function main() {
    const modelPath = process.env.DIDAR_LLM_MODEL_PATH;
    if (!modelPath || !modelPath.toLowerCase().endsWith(".gguf") || !(await stat(resolve(modelPath))).isFile()) {
        throw new Error("DIDAR_LLM_MODEL_PATH must point to the local Qwen3 4B GGUF file.");
    }
    const port = envInteger("DIDAR_LLM_PORT", 11434, 1, 65535);
    const threads = envInteger("DIDAR_LLM_THREADS", Math.min(4, availableParallelism()), 1, availableParallelism());
    const timeoutSeconds = envInteger("DIDAR_LLM_TIMEOUT_SECONDS", 170, 5, 900);
    const { getLlama, LlamaChatSession, QwenChatWrapper } = await import("node-llama-cpp");
    const llama = await getLlama({ gpu: false, build: "never", skipDownload: true, maxThreads: threads });
    if (llama.gpu !== false) {
        throw new Error("CPU-only backend could not be verified.");
    }
    const model = await llama.loadModel({ modelPath: resolve(modelPath), gpuLayers: 0 });
    if (model.gpuLayers !== 0) {
        throw new Error("GPU offload is forbidden for the local inference service.");
    }
    const context = await model.createContext({ contextSize: CONTEXT_SIZE, threads, sequences: 1 });
    const wrapper = new QwenChatWrapper({ thoughts: "discourage" });
    const infer = async (chat, signal) => {
        // Allow for Qwen's message boundaries and generation budget. Oversized
        // prompts fail without silently dropping evidence from the context.
        const inputTokens = model.tokenize(chat.system).length + model.tokenize(chat.user).length;
        if (inputTokens + chat.maxTokens + 64 > chat.contextSize) {
            throw new RequestError(400, "Prompt and generation budget exceed context.");
        }
        const grammar = chat.schema
            ? await llama.createGrammarForJsonSchema(chat.schema)
            : await llama.getGrammarFor("json");
        const sequence = context.getSequence();
        const session = new LlamaChatSession({ contextSequence: sequence, chatWrapper: wrapper, systemPrompt: chat.system });
        try {
            const before = sequence.tokenMeter.getState();
            const result = await session.promptWithMeta(chat.user, {
                grammar,
                maxTokens: chat.maxTokens,
                temperature: 0,
                signal,
            });
            if (result.stopReason === "abort" || result.stopReason === "functionCalls") {
                throw new Error("Incomplete inference.");
            }
            const used = sequence.tokenMeter.diff(before);
            if (chat.schema) grammar.parse(result.responseText);
            return {
                content: result.responseText.trim(),
                doneReason: result.stopReason === "maxTokens" ? "length" : "stop",
                promptTokens: used.usedInputTokens,
                outputTokens: used.usedOutputTokens,
            };
        } finally {
            session.dispose({ disposeSequence: true });
        }
    };
    const server = createLocalServer(infer, { timeoutSeconds });
    server.listen(port, HOST, () => {
        console.log(`Local ${MODEL_TAG} inference listening on http://${HOST}:${port} (CPU, ${threads} threads, GPU backend=${llama.gpu}, GPU layers=${model.gpuLayers}).`);
    });
    server.on("error", (error) => {
        console.error(error.message);
        process.exitCode = 1;
    });
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
    main().catch((error) => {
        console.error(error.message);
        process.exitCode = 1;
    });
}
