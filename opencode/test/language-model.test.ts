import { describe, expect, test } from "bun:test"
import { MuseLanguageModel } from "../src/language-model.ts"

function sseResponse(events: Array<[string, unknown]>): Response {
  const body = events.map(([name, data]) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`).join("")
  return new Response(body, { headers: { "content-type": "text/event-stream" } })
}

const headers = { "x-opencode-session-id": "ses_1", "x-muse-request-kind": "primary" }
const prompt = [
  { role: "system", content: "rules" },
  { role: "user", content: [{ type: "text", text: "hello" }] },
]

describe("MuseLanguageModel", () => {
  test("doStream maps text, tool calls, finish; sends delta only", async () => {
    let sent: any
    const model = new MuseLanguageModel("muse", {
      bridgeUrl: "http://127.0.0.1:8788",
      states: new Map(),
      fetchFn: (async (_url: string, init: any) => {
        sent = JSON.parse(init.body)
        return sseResponse([
          ["text", { delta: "working" }],
          ["tool_calls", { calls: [{ id: "c1", name: "read", input: { path: "/tmp/x" } }] }],
          ["done", { text: "working", finishReason: "tool-calls", sideChatId: "chat-1" }],
        ])
      }) as typeof fetch,
    })
    const { stream } = await model.doStream({ prompt, headers, tools: [{ type: "function", name: "read", description: "Read", inputSchema: {} }] })
    const parts: any[] = []
    for await (const part of stream as any) parts.push(part)
    expect(sent.session_id).toBe("ses_1")
    expect(sent.system).toBe("rules")
    expect(sent.delta).toEqual([{ role: "user", parts: [{ type: "text", text: "hello" }] }])
    expect(parts.map((p) => p.type)).toEqual([
      "stream-start",
      "text-start",
      "text-delta",
      "text-end",
      "tool-input-start",
      "tool-input-delta",
      "tool-input-end",
      "tool-call",
      "finish",
    ])
    expect(parts.at(-1).finishReason.unified).toBe("tool-calls")
  })

  test("second turn does not resend system or history", async () => {
    const bodies: any[] = []
    const states = new Map()
    const model = new MuseLanguageModel("muse", {
      bridgeUrl: "http://127.0.0.1:8788",
      states,
      fetchFn: (async (_url: string, init: any) => {
        bodies.push(JSON.parse(init.body))
        return sseResponse([
          ["text", { delta: "ok" }],
          ["done", { text: "ok", finishReason: "stop" }],
        ])
      }) as typeof fetch,
    })
    await model.doGenerate({ prompt, headers })
    const prompt2 = [...prompt, { role: "assistant", content: [{ type: "text", text: "ok" }] }, { role: "user", content: [{ type: "text", text: "again" }] }]
    await model.doGenerate({ prompt: prompt2, headers })
    expect(bodies[1].system).toBeNull()
    expect(bodies[1].delta).toEqual([{ role: "user", parts: [{ type: "text", text: "again" }] }])
  })

  test("title kind answered locally without fetch", async () => {
    const model = new MuseLanguageModel("muse", {
      bridgeUrl: "http://127.0.0.1:8788",
      states: new Map(),
      fetchFn: (async () => {
        throw new Error("should not fetch")
      }) as typeof fetch,
    })
    const result = await model.doGenerate({ prompt, headers: { ...headers, "x-muse-request-kind": "title" } })
    expect(result.content).toEqual([{ type: "text", text: "hello" }])
  })

  test("bridge unreachable gives clear error", async () => {
    const model = new MuseLanguageModel("muse", {
      bridgeUrl: "http://127.0.0.1:8788",
      states: new Map(),
      fetchFn: (async () => {
        throw new Error("connect ECONNREFUSED")
      }) as typeof fetch,
    })
    await expect(model.doGenerate({ prompt, headers })).rejects.toThrow("Muse bridge unreachable at http://127.0.0.1:8788")
  })
})
