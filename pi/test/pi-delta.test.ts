import { describe, expect, test } from "bun:test"
import { extractPiDelta } from "../src/pi-delta.ts"

const tools = [{ name: "read", description: "Read a file", inputSchema: { type: "object" } }]
const user = (text: string) => ({ role: "user", content: text, timestamp: 1 })
const assistantCall = {
  role: "assistant",
  content: [{ type: "toolCall", id: "call-1", name: "read", arguments: { path: "/tmp/a.txt" } }],
  timestamp: 2,
}
const toolResult = {
  role: "toolResult",
  toolCallId: "call-1",
  toolName: "read",
  content: [
    { type: "text", text: "file body" },
    { type: "image", data: "aGk=", mimeType: "image/png" },
  ],
  isError: false,
  timestamp: 3,
}

describe("extractPiDelta", () => {
  test("first turn sends system, tools, and latest user batch with image", () => {
    const result = extractPiDelta(undefined, {
      system: "sys",
      tools,
      messages: [
        { role: "system", content: "sys", timestamp: 0 },
        user("old"),
        { role: "assistant", content: [{ type: "text", text: "hi" }], timestamp: 1 },
        {
          role: "user",
          content: [
            { type: "text", text: "look" },
            { type: "image", data: "aGk=", mimeType: "image/jpeg" },
          ],
          timestamp: 2,
        },
      ],
    })
    expect(result.system).toBe("sys")
    expect(result.tools).toEqual(tools)
    expect(result.reset).toBe(false)
    expect(result.delta).toEqual([
      {
        role: "user",
        parts: [
          { type: "text", text: "look" },
          { type: "file", mediaType: "image/jpeg", dataBase64: "aGk=" },
        ],
      },
    ])
  })

  test("later turn sends only the tool-result suffix, with target and files", () => {
    const first = extractPiDelta(undefined, { system: "sys", tools, messages: [user("read it")] })
    const second = extractPiDelta(first.nextState, {
      system: "sys",
      tools,
      messages: [user("read it"), assistantCall, toolResult],
    })
    expect(second.system).toBeNull()
    expect(second.tools).toBeNull()
    expect(second.reset).toBe(false)
    expect(second.delta).toEqual([
      {
        role: "tool",
        results: [
          {
            toolCallId: "call-1",
            toolName: "read",
            target: "/tmp/a.txt",
            output: "file body",
            isError: false,
            files: [{ type: "file", mediaType: "image/png", dataBase64: "aGk=" }],
          },
        ],
      },
    ])
  })

  test("system change resends system only", () => {
    const first = extractPiDelta(undefined, { system: "sys", tools, messages: [user("a")] })
    const second = extractPiDelta(first.nextState, {
      system: "sys v2",
      tools,
      messages: [user("a"), { role: "assistant", content: [{ type: "text", text: "ok" }], timestamp: 2 }, user("b")],
    })
    expect(second.system).toBe("sys v2")
    expect(second.tools).toBeNull()
    expect(second.delta).toEqual([{ role: "user", parts: [{ type: "text", text: "b" }] }])
  })

  test("compaction summary rewrite sends post-summary delta without reset", () => {
    const first = extractPiDelta(undefined, { system: "sys", tools, messages: [user("a"), user("b")] })
    const second = extractPiDelta(first.nextState, {
      system: "sys",
      tools,
      messages: [
        { role: "compactionSummary", summary: "placeholder", tokensBefore: 100, timestamp: 5 },
        user("c"),
      ],
    })
    expect(second.reset).toBe(false)
    expect(second.delta).toEqual([{ role: "user", parts: [{ type: "text", text: "c" }] }])
  })

  test("rewritten history without summary resets", () => {
    const first = extractPiDelta(undefined, { system: "sys", tools, messages: [user("a"), user("b")] })
    const second = extractPiDelta(first.nextState, { system: "sys", tools, messages: [user("edited")] })
    expect(second.reset).toBe(true)
    expect(second.delta).toEqual([{ role: "user", parts: [{ type: "text", text: "edited" }] }])
  })

  test("bash execution becomes a user entry unless excluded", () => {
    const result = extractPiDelta(undefined, {
      system: "sys",
      tools,
      messages: [
        { role: "bashExecution", command: "ls", output: "a.txt", exitCode: 0, timestamp: 1 },
        user("what is that"),
      ],
    })
    expect(result.delta[0]).toEqual({ role: "user", parts: [{ type: "text", text: "[bash] $ ls (exit 0)\na.txt" }] })
  })
})
