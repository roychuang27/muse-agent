import { describe, expect, test } from "bun:test"
import { COMPACTION_SUMMARY, extractDelta } from "../src/delta.ts"

const sys = { role: "system", content: "[System Prompt] rules" }
const user = (text: string) => ({ role: "user", content: [{ type: "text", text }] })
const assistant = (text: string) => ({ role: "assistant", content: [{ type: "text", text }] })
const tools = [{ name: "read", description: "Read", inputSchema: { type: "object" } }]

describe("extractDelta", () => {
  test("first turn sends system, tools, latest user only", () => {
    const r = extractDelta(undefined, [sys, user("old"), assistant("hi"), user("new")], tools)
    expect(r.system).toContain("rules")
    expect(r.tools).toEqual(tools)
    expect(r.reset).toBe(false)
    expect(r.delta).toEqual([{ role: "user", parts: [{ type: "text", text: "new" }] }])
  })

  test("append turn sends only suffix, no system/tools resend", () => {
    const first = extractDelta(undefined, [sys, user("one")], tools)
    const second = extractDelta(first.nextState, [sys, user("one"), assistant("ok"), user("two")], tools)
    expect(second.system).toBeNull()
    expect(second.tools).toBeNull()
    expect(second.delta).toEqual([{ role: "user", parts: [{ type: "text", text: "two" }] }])
  })

  test("system change resends system once", () => {
    const first = extractDelta(undefined, [sys, user("one")], tools)
    const changed = { role: "system", content: "new rules" }
    const second = extractDelta(first.nextState, [changed, user("one"), assistant("ok"), user("two")], tools)
    expect(second.system).toBe("new rules")
  })

  test("tool result batch carries name, target, error flag", () => {
    const call = {
      role: "assistant",
      content: [{ type: "tool-call", toolCallId: "c1", toolName: "read", input: { path: "/tmp/x" } }],
    }
    const result = {
      role: "tool",
      content: [{ type: "tool-result", toolCallId: "c1", toolName: "read", output: { type: "error-text", value: "nope" } }],
    }
    const first = extractDelta(undefined, [sys, user("read it")], tools)
    const second = extractDelta(first.nextState, [sys, user("read it"), call, result], tools)
    expect(second.delta).toEqual([
      { role: "tool", results: [{ toolCallId: "c1", toolName: "read", target: "/tmp/x", output: "nope", isError: true }] },
    ])
  })

  test("multimodal file part forwards base64", () => {
    const msg = {
      role: "user",
      content: [
        { type: "text", text: "look" },
        { type: "file", mediaType: "image/png", filename: "a.png", data: "data:image/png;base64,QUJD" },
      ],
    }
    const r = extractDelta(undefined, [sys, msg], tools)
    expect(r.delta[0]).toEqual({
      role: "user",
      parts: [
        { type: "text", text: "look" },
        { type: "file", mediaType: "image/png", filename: "a.png", dataBase64: "QUJD" },
      ],
    })
  })

  test("rewritten history resets", () => {
    const first = extractDelta(undefined, [sys, user("one")], tools)
    const second = extractDelta(first.nextState, [sys, user("edited"), assistant("ok"), user("two")], tools)
    expect(second.reset).toBe(true)
    expect(second.delta).toEqual([{ role: "user", parts: [{ type: "text", text: "two" }] }])
  })

  test("compaction summary excluded, no reset", () => {
    const first = extractDelta(undefined, [sys, user("one")], tools)
    const state = { ...first.nextState, compacted: true }
    const second = extractDelta(state, [sys, user(COMPACTION_SUMMARY), user("two")], tools)
    expect(second.reset).toBe(false)
    expect(second.delta).toEqual([{ role: "user", parts: [{ type: "text", text: "two" }] }])
  })
})

