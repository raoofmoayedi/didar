import assert from "node:assert/strict";
import { once } from "node:events";
import { test } from "node:test";
import { createLocalServer, parseChatRequest } from "./local_llm_server.mjs";

function requestBody() {
    return {
        model: "qwen3:4b",
        messages: [
            { role: "system", content: "Return the selected product's explicit identity." },
            { role: "user", content: "حافظه داخلی: ۲۵۶ گیگابایت" },
        ],
        stream: false,
        think: false,
        options: { temperature: 0, num_gpu: 0, num_predict: 1500, num_ctx: 8192 },
        format: {
            type: "object",
            properties: {
                decision: { type: "string", enum: ["match", "reject", "unsure"] },
                candidate_id: { type: ["integer", "null"] },
            },
            required: ["decision", "candidate_id"],
            additionalProperties: false,
        },
    };
}

test("matching's schema is accepted and normalized for the grammar", () => {
    const chat = parseChatRequest(requestBody());
    assert.equal(chat.user, "حافظه داخلی: ۲۵۶ گیگابایت");
    assert.deepEqual(chat.schema.properties.decision, { enum: ["match", "reject", "unsure"] });
    assert.deepEqual(chat.schema.properties.candidate_id, { type: ["integer", "null"] });
    assert.equal(chat.maxTokens, 1500);
    assert.equal(chat.contextSize, 8192);
    assert.equal(parseChatRequest({ ...requestBody(), format: "json" }).schema, null);
});

test("nonlocal model names, tools, images, GPU and unbounded generation are rejected", () => {
    const valid = requestBody();
    const invalid = [
        { ...valid, model: "qwen3:4b-cloud" },
        { ...valid, model: "https://example.com/model.gguf" },
        { ...valid, tools: [{}] },
        { ...valid, messages: [valid.messages[0], { ...valid.messages[1], images: ["a"] }] },
        { ...valid, options: { num_gpu: 1 } },
        { ...valid, options: { num_ctx: 100_000 } },
        { ...valid, options: { num_predict: 100_000 } },
        { ...valid, options: { temperature: 0.5 } },
        { ...valid, stream: true },
        { ...valid, think: true },
        { ...valid, format: { ...valid.format, required: [] } },
        { ...valid, format: { ...valid.format, additionalProperties: true } },
        { ...valid, format: { ...valid.format, properties: { decision: { $ref: "https://example.com/schema" } }, required: ["decision"] } },
    ];
    for (const body of invalid) assert.throws(() => parseChatRequest(body), { status: 400 });
});

test("HTTP contract, busy fallback, browser guard and failure handling", async (t) => {
    let startInference;
    let finishInference;
    const started = new Promise((resolve) => { startInference = resolve; });
    const result = new Promise((resolve) => { finishInference = resolve; });
    let calls = 0;
    const server = createLocalServer(async () => {
        calls += 1;
        startInference();
        return result;
    });
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    t.after(() => server.close());
    const base = `http://127.0.0.1:${server.address().port}`;
    const health = await fetch(`${base}/health`).then((response) => response.json());
    assert.deepEqual(health, { status: "ok", model: "qwen3:4b", processor: "CPU", busy: false });
    const call = (body, extraHeaders = {}) => fetch(`${base}/api/chat`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...extraHeaders },
        body: JSON.stringify(body),
    });
    assert.equal((await call({ ...requestBody(), options: { num_gpu: 1 } })).status, 400);
    assert.equal((await call(requestBody(), { Origin: "https://example.com" })).status, 403);
    assert.equal((await fetch(`${base}/api/pull`)).status, 404);
    const pending = call(requestBody());
    await started;
    assert.equal((await call(requestBody())).status, 429);
    finishInference({ content: '{"decision":"unsure","candidate_id":null}', doneReason: "stop", promptTokens: 42, outputTokens: 10 });
    const response = await pending;
    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), {
        model: "qwen3:4b",
        message: { role: "assistant", content: '{"decision":"unsure","candidate_id":null}' },
        done: true,
        done_reason: "stop",
        prompt_eval_count: 42,
        eval_count: 10,
    });
    assert.equal(calls, 1);
});
