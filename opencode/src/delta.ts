// Delta extraction: OpenCode hands the model the full prompt every turn;
// only the new user/tool messages cross to the bridge. Muse side chats
// hold the history, so previous context is never resent.

import { hashText, stableStringify } from "../../shared/hash.ts"
import { partsOf, toDeltaEntries, toolTargets, type AnyMessage } from "./message-parts.ts"
import { COMPACTION_SUMMARY, type DeltaEntry, type DeltaResult, type SessionState, type ToolDef } from "../../shared/protocol.ts"

export { COMPACTION_SUMMARY } from "../../shared/protocol.ts"
export type { DeltaEntry, DeltaResult, FilePart, SessionState, ToolDef } from "../../shared/protocol.ts"

function messageHash(message: AnyMessage): string {
  return hashText(stableStringify({ role: message.role, content: message.content }))
}

function latestBatch(messages: AnyMessage[]): AnyMessage[] {
  const batch: AnyMessage[] = []
  for (let i = messages.length - 1; i >= 0; i--) {
    if (messages[i].role === "user" || messages[i].role === "tool") batch.unshift(messages[i])
    else break
  }
  return batch
}

function isCompactionSummary(message: AnyMessage): boolean {
  return message.role === "user" && partsOf(message).some((p) => p?.type === "text" && String(p.text).includes(COMPACTION_SUMMARY))
}

export function extractDelta(
  prev: SessionState | undefined,
  prompt: AnyMessage[],
  tools: ToolDef[] | undefined,
): DeltaResult {
  const system = prompt
    .filter((m) => m.role === "system")
    .map((m) => (typeof m.content === "string" ? m.content : ""))
    .filter(Boolean)
    .join("\n\n")
  const messages = prompt.filter((m) => m.role !== "system")
  const hashes = messages.map(messageHash)
  const systemHash = system ? hashText(system) : undefined
  const toolsHash = tools ? hashText(stableStringify(tools)) : undefined
  const targets = toolTargets(prompt)

  let delta: DeltaEntry[]
  let reset = false
  if (!prev || prev.hashes.length === 0) {
    // New or resumed session: only the latest turn crosses. The bridge
    // binding by session ID finds any existing side chat.
    const batch = latestBatch(messages).filter((m) => !isCompactionSummary(m))
    delta = toDeltaEntries(batch, targets)
  } else {
    let prefix = 0
    while (prefix < prev.hashes.length && prefix < hashes.length && prev.hashes[prefix] === hashes[prefix]) prefix++
    if (prefix === prev.hashes.length) {
      delta = toDeltaEntries(messages.slice(prefix), targets)
    } else if (prev.compacted) {
      // History was compacted into our placeholder summary; the side chat
      // keeps the real context, so send only what follows the summary.
      const start = messages.findIndex(isCompactionSummary)
      const rest = start >= 0 ? messages.slice(start + 1) : latestBatch(messages)
      delta = toDeltaEntries(rest.filter((m) => !isCompactionSummary(m)), targets)
      if (!delta.length) delta = toDeltaEntries(latestBatch(messages).filter((m) => !isCompactionSummary(m)), targets)
    } else {
      // History rewritten (edit/fork): start a fresh side chat.
      reset = true
      delta = toDeltaEntries(latestBatch(messages), targets)
    }
  }
  if (!delta.length) delta = [{ role: "user", parts: [{ type: "text", text: "Continue." }] }]

  return {
    system: system && systemHash !== prev?.systemHash ? system : null,
    tools: tools && toolsHash !== prev?.toolsHash ? tools : null,
    delta,
    reset,
    nextState: { hashes, systemHash, toolsHash },
  }
}
