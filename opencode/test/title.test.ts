import { describe, expect, test } from "bun:test"
import { deriveTitle, firstUserText, generateTitle } from "../src/title.ts"

function sseResponse(events: Array<[string, unknown]>): Response {
  const body = events.map(([name, data]) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`).join("")
  return new Response(body, { headers: { "content-type": "text/event-stream" } })
}

const user = (text: string) => ({ role: "user", content: [{ type: "text", text }] })

describe("deriveTitle", () => {
  test("first user text, collapsed and capped", () => {
    expect(deriveTitle([user("  fix   the bug  ")])).toBe("fix the bug")
    expect(deriveTitle([])).toBe("Muse session")
  })
})

describe("generateTitle", () => {
  test("generateTitle sends only request + minimal instruction, sanitizes reply", async () => {
    let sent: any
    const title = await generateTitle("please fix the login bug on safari", {
      bridgeUrl: "http://127.0.0.1:8788",
      fetchFn: (async (_url: string, init: any) => {
        sent = JSON.parse(init.body)
        return sseResponse([
          ["text", { delta: '"Fix Safari login bug"\nextra line' }],
          ["done", { text: '"Fix Safari login bug"\nextra line', finishReason: "stop" }],
        ])
      }) as typeof fetch,
    })
    expect(title).toBe("Fix Safari login bug")
    expect(sent.kind).toBe("generate")
    expect(sent.system).toBeNull()
    expect(sent.tools).toEqual([])
    const sentText = sent.delta[0].parts[0].text
    expect(sentText).toContain("please fix the login bug on safari")
    expect(sentText).toContain("one short title line")
    // OpenCode's title-generation prompt must not be forwarded.
    expect(sentText).not.toContain("You are generating")
  })

  test("generateTitle returns null on bridge failure", async () => {
    const title = await generateTitle("hello", {
      bridgeUrl: "http://127.0.0.1:8788",
      fetchFn: (async () => {
        throw new Error("down")
      }) as typeof fetch,
    })
    expect(title).toBeNull()
  })

  test("firstUserText extracts first user message text", () => {
    expect(
      firstUserText([
        { role: "assistant", content: [{ type: "text", text: "x" }] },
        { role: "user", content: [{ type: "text", text: "do the thing" }] },
      ]),
    ).toBe("do the thing")
    expect(firstUserText([])).toBe("")
  })
})
