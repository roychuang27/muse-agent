// Delta extraction for Pi: Pi hands the provider the full transcript
// every turn; only new user/tool messages cross to the bridge. The
// bound Muse side chat holds the history, mirroring the OpenCode
// plugin's delta semantics over Pi message shapes.

import { hashText, stableStringify } from "../../shared/hash.ts"
import {
  COMPACTION_SUMMARY,
  type DeltaEntry,
  type DeltaResult,
  type FilePart,
  type SessionState,
  type ToolDef,
} from "../../shared/protocol.ts"

export type PiMessage = { role: string; [key: string]: any }

export interface PiDeltaInput {
  system: string
  tools: ToolDef[]
  messages: PiMessage[]
}

const TARGET_KEYS = ["path", "filePath", "file_path", "file", "command", "pattern", "query", "url", "name", "id"]
const BATCH_ROLES = new Set(["user", "toolResult", "custom", "bashExecution"])

function messageHash(message: PiMessage): string {
  return hashText(
    stableStringify({
      role: message.role,
      content: message.content,
      toolCallId: message.toolCallId,
      toolName: message.toolName,
      summary: message.summary,
      command: message.command,
      output: message.output,
    }),
  )
}

function toolTargets(messages: PiMessage[]): Map<string, string> {
  const targets = new Map<string, string>()
  for (const message of messages) {
    if (message.role !== "assistant" || !Array.isArray(message.content)) continue
    for (const block of message.content) {
      if (block?.type !== "toolCall" || !block.id) continue
      const args = block.arguments && typeof block.arguments === "object" ? block.arguments : {}
      for (const key of TARGET_KEYS) {
        if (typeof args[key] === "string" && args[key]) {
          targets.set(block.id, args[key])
          break
        }
      }
    }
  }
  return targets
}

function userParts(content: unknown): Array<{ type: "text"; text: string } | FilePart> {
  if (typeof content === "string") return content ? [{ type: "text", text: content }] : []
  if (!Array.isArray(content)) return []
  const parts: Array<{ type: "text"; text: string } | FilePart> = []
  for (const block of content) {
    if (block?.type === "text" && block.text) parts.push({ type: "text", text: String(block.text) })
    else if (block?.type === "image" && block.data)
      parts.push({ type: "file", mediaType: block.mimeType ?? "image/png", dataBase64: String(block.data) })
  }
  return parts
}

function entryFor(message: PiMessage, targets: Map<string, string>): DeltaEntry | null {
  if (message.role === "user" || message.role === "custom") {
    const parts = userParts(message.content)
    return parts.length ? { role: "user", parts } : null
  }
  if (message.role === "bashExecution") {
    if (message.excludeFromContext) return null
    const exit = message.exitCode === undefined ? "" : " (exit " + message.exitCode + ")"
    const text = "[bash] $ " + String(message.command ?? "") + exit + "\n" + String(message.output ?? "")
    return { role: "user", parts: [{ type: "text", text }] }
  }
  if (message.role === "toolResult") {
    const texts: string[] = []
    const files: FilePart[] = []
    for (const block of Array.isArray(message.content) ? message.content : []) {
      if (block?.type === "text") texts.push(String(block.text ?? ""))
      else if (block?.type === "image" && block.data)
        files.push({ type: "file", mediaType: block.mimeType ?? "image/png", dataBase64: String(block.data) })
    }
    return {
      role: "tool",
      results: [
        {
          toolCallId: String(message.toolCallId ?? ""),
          toolName: String(message.toolName ?? "tool"),
          target: targets.get(message.toolCallId),
          output: texts.join("\n"),
          isError: Boolean(message.isError),
          ...(files.length ? { files } : {}),
        },
      ],
    }
  }
  // Assistant, system, and summary messages never cross: Muse already
  // has its own replies, and summaries are local Pi bookkeeping.
  return null
}

function toEntries(messages: PiMessage[], targets: Map<string, string>): DeltaEntry[] {
  const entries: DeltaEntry[] = []
  for (const message of messages) {
    const entry = entryFor(message, targets)
    if (entry) entries.push(entry)
  }
  return entries
}

function latestBatch(messages: PiMessage[]): PiMessage[] {
  const batch: PiMessage[] = []
  for (let i = messages.length - 1; i >= 0; i--) {
    if (BATCH_ROLES.has(messages[i].role)) batch.unshift(messages[i])
    else break
  }
  return batch
}

function isSummary(message: PiMessage): boolean {
  if (message.role === "compactionSummary" || message.role === "branchSummary") return true
  return message.role === "user" && userParts(message.content).some((p) => p.type === "text" && p.text.includes(COMPACTION_SUMMARY))
}

export function extractPiDelta(prev: SessionState | undefined, input: PiDeltaInput): DeltaResult {
  const messages = input.messages.filter((m) => m.role !== "system")
  const hashes = messages.map(messageHash)
  const systemHash = input.system ? hashText(input.system) : undefined
  const toolsHash = hashText(stableStringify(input.tools))
  const targets = toolTargets(messages)

  let delta: DeltaEntry[]
  let reset = false
  if (!prev || prev.hashes.length === 0) {
    // New or resumed session: only the latest turn crosses. The bridge
    // binding by session ID finds any existing side chat.
    delta = toEntries(latestBatch(messages).filter((m) => !isSummary(m)), targets)
  } else {
    let prefix = 0
    while (prefix < prev.hashes.length && prefix < hashes.length && prev.hashes[prefix] === hashes[prefix]) prefix++
    if (prefix === prev.hashes.length) {
      delta = toEntries(messages.slice(prefix), targets)
    } else if (messages.some(isSummary)) {
      // History was compacted/branched into a summary; the side chat
      // keeps the real context, so send only what follows the summary.
      let start = -1
      messages.forEach((m, i) => {
        if (isSummary(m)) start = i
      })
      delta = toEntries(messages.slice(start + 1).filter((m) => !isSummary(m)), targets)
      if (!delta.length) delta = toEntries(latestBatch(messages).filter((m) => !isSummary(m)), targets)
    } else {
      // History rewritten (edit/fork in place): fresh side chat.
      reset = true
      delta = toEntries(latestBatch(messages), targets)
    }
  }
  if (!delta.length) delta = [{ role: "user", parts: [{ type: "text", text: "Continue." }] }]

  return {
    system: input.system && systemHash !== prev?.systemHash ? input.system : null,
    tools: toolsHash !== prev?.toolsHash ? input.tools : null,
    delta,
    reset,
    nextState: { hashes, systemHash, toolsHash, compacted: messages.some(isSummary) || undefined },
  }
}
