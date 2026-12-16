import { describe, expect, test } from "bun:test"
import { makeStreamSimple } from "../src/stream.ts"

const model = { api: "muse-delta", provider: "muse-pi", id: "muse" }
const tools = [{ name: "read", description: "Read", parameters: { type: "object" } }]

function sse(events: Array<[string, unknown]>): string {
  return events.map(([name, data]) => "event: " + name + "\ndata: " + JSON.stringify(data) + "\n\n").join("")
}

function harness(responses: string[]) {
  const payloads: any[] = []
  const states = new Map()
  let call = 0
  const streamSimple = makeStreamSimple({
    bridgeUrl: "http://127.0.0.1:8788",
    states,
    session: () => ({ id: "sess-1", cwd: "/home/roychuang/Vibe" }),
    createStream: () => {
      const events: any[] = []
      return {
        events,
        push: (event: any) => events.push(event),
        end: () => events.push({ type: "__end" }),
      } as any
    },
    collapse: (context: any) => context,
    systemPrompt: (messages: any[]) => messages.find((m) => m.role === "system")?.content ?? "",
    tools: () => tools,
    fetchFn: (async (_url: string, init: any) => {
      payloads.push(JSON.parse(init.body))
      return new Response(responses[call++], { status: 200, headers: { "content-type": "text/event-stream" } })
    }) as any,
  })
  return { streamSimple, payloads, states }
}

async function settle(stream: any) {
  for (let i = 0; i < 50 && !stream.events.some((e: any) => e.type === "__end"); i++)
    await new Promise((resolve) => setTimeout(resolve, 5))
  return stream.events
}

const context = (messages: any[]) => ({
  messages: [{ role: "system", content: "sys", timestamp: 0 }, ...messages],
})

describe("makeStreamSimple", () => {
  test("streams text and tool calls, binds pi session, advances state", async () => {
    const { streamSimple, payloads, states } = harness([
      sse([
        ["text", { delta: "reading" }],
        ["tool_calls", { calls: [{ id: "call-1", name: "read", input: { path: "/tmp/a.txt" } }] }],
        ["done", { text: "reading", finishReason: "tool-calls", sideChatId: "chat-1" }],
      ]),
      sse([
        ["text", { delta: "done" }],
        ["done", { text: "done", finishReason: "stop", sideChatId: "chat-1" }],
      ]),
    ])
    const first = await settle(streamSimple(model, context([{ role: "user", content: "read it", timestamp: 1 }])))
    expect(payloads[0].session_id).toBe("pi:sess-1")
    expect(payloads[0].harness).toBe("pi")
    expect(payloads[0].cwd).toBe("/home/roychuang/Vibe")
    expect(payloads[0].system).toBe("sys")
    expect(payloads[0].tools).toEqual([{ name: "read", description: "Read", inputSchema: { type: "object" } }])
    expect(first.map((e: any) => e.type)).toEqual([
      "start",
      "text_start",
      "text_delta",
      "text_end",
      "toolcall_start",
      "toolcall_delta",
      "toolcall_end",
      "done",
      "__end",
    ])
    const done = first.find((e: any) => e.type === "done")
    expect(done.reason).toBe("toolUse")
    expect(done.message.content[1]).toEqual({
      type: "toolCall",
      id: "call-1",
      name: "read",
      arguments: { path: "/tmp/a.txt" },
    })
    expect(states.has("pi:sess-1")).toBe(true)

    const second = await settle(
      streamSimple(
        model,
        context([
          { role: "user", content: "read it", timestamp: 1 },
          {
            role: "assistant",
            content: [{ type: "toolCall", id: "call-1", name: "read", arguments: { path: "/tmp/a.txt" } }],
            timestamp: 2,
          },
          {
            role: "toolResult",
            toolCallId: "call-1",
            toolName: "read",
            content: [{ type: "text", text: "body" }],
            isError: false,
            timestamp: 3,
          },
        ]),
      ),
    )
    expect(payloads[1].system).toBeNull()
    expect(payloads[1].tools).toBeNull()
    expect(payloads[1].delta).toEqual([
      {
        role: "tool",
        results: [{ toolCallId: "call-1", toolName: "read", target: "/tmp/a.txt", output: "body", isError: false }],
      },
    ])
    expect(second.find((e: any) => e.type === "done").reason).toBe("stop")
  })

  test("bridge error event terminates with error and keeps state", async () => {
    const { streamSimple, states } = harness([sse([["error", { message: "boom", code: "gateway_error" }]])])
    const events = await settle(streamSimple(model, context([{ role: "user", content: "hi", timestamp: 1 }])))
    const error = events.find((e: any) => e.type === "error")
    expect(error.reason).toBe("error")
    expect(error.error.errorMessage).toBe("boom")
    expect(states.size).toBe(0)
  })
})
