import { describe, expect, test } from "bun:test"
import { enforcePermission } from "../src/permissions.ts"

const ROOT = "/home/user/Vibe"
const sessions = new Set(["ses_muse"])

function ev(action: string, resources: string[], effect = "allow", sessionID = "ses_muse") {
  const event: any = { sessionID, action, resources, effect }
  enforcePermission(event, sessions, ROOT)
  return event.effect
}

describe("enforcePermission", () => {
  test("web and question always allow, even if config asks", () => {
    expect(ev("webfetch", ["https://example.com"], "ask")).toBe("allow")
    expect(ev("websearch", ["query"], "ask")).toBe("allow")
    expect(ev("question", ["*"], "ask")).toBe("allow")
  })

  test("inside ~/Vibe allows, outside asks", () => {
    expect(ev("edit", ["/home/user/Vibe/proj/file.ts"])).toBe("allow")
    expect(ev("edit", ["proj/file.ts"])).toBe("allow")
    expect(ev("read", ["/home/user/Vibe/README.md"])).toBe("allow")
    expect(ev("edit", ["/home/user/.config/opencode/opencode.json"])).toBe("ask")
    expect(ev("read", ["/etc/passwd"])).toBe("ask")
    expect(ev("external_directory", ["/home/user/Vibe/proj/*"])).toBe("allow")
    expect(ev("external_directory", ["/home/user/.config/*"])).toBe("ask")
    expect(ev("external_directory", ["*"])).toBe("ask")
    expect(ev("glob", ["/home/user/.config/**/*.json"])).toBe("ask")
    expect(ev("edit", ["../outside.txt"])).toBe("ask")
  })

  test(".env reads ask, .env.example allows", () => {
    expect(ev("read", ["proj/.env"])).toBe("ask")
    expect(ev("read", ["/home/user/Vibe/proj/.env.local"])).toBe("ask")
    expect(ev("read", ["proj/.env.example"])).toBe("allow")
  })

  test("default ask for everything else", () => {
    for (const action of ["subagent", "skill", "execute", "generate_image", "some_mcp_tool"]) {
      expect(ev(action, ["*"])).toBe("ask")
    }
  })

  test("shell inside ~/Vibe allows, outside paths ask", () => {
    expect(ev("shell", ["ls -la"])).toBe("allow")
    expect(ev("shell", ["cat /home/user/Vibe/README.md"])).toBe("allow")
    expect(ev("shell", ["cat ~/Vibe/README.md"])).toBe("allow")
    expect(ev("shell", ["cat /etc/hostname"])).toBe("ask")
    expect(ev("shell", ["cat ~/.config/opencode/opencode.json"])).toBe("ask")
    expect(ev("shell", ["cd /etc && ls"])).toBe("ask")
    expect(ev("shell", ["cat ../secret.txt"])).toBe("ask")
    expect(ev("shell", ["/usr/bin/python3 script.py > /dev/null"])).toBe("allow")
    expect(ev("grep", ["pattern"])).toBe("allow")
  })

  test("other sessions and deny untouched", () => {
    expect(ev("subagent", ["*"], "allow", "ses_other")).toBe("allow")
    expect(ev("edit", ["/home/user/Vibe/x"], "deny")).toBe("deny")
  })
})
