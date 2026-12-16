// Session titles: heuristic from the first user message, or an
// ephemeral Muse generate turn summarizing the request.

import { collectTurnText, type BridgeConnection } from "../../shared/bridge-client.ts"
import { partsOf, type AnyMessage } from "./message-parts.ts"

const TITLE_TIMEOUT_MS = 60_000

// Matches any run of whitespace, for collapsing titles to one line.
const WHITESPACE_RUN = /\s+/g

function collapseWhitespace(text: string): string {
  return text.replace(WHITESPACE_RUN, " ").trim()
}

/** Full text of the first user message (for title summarization). */
export function firstUserText(messages: unknown): string {
  const list = Array.isArray(messages) ? messages : []
  for (const message of list) {
    if ((message as AnyMessage)?.role !== "user") continue
    const text = partsOf(message as AnyMessage)
      .filter((p) => p?.type === "text")
      .map((p) => String(p.text))
      .join("\n")
      .trim()
    if (text) return text
  }
  return ""
}

export function deriveTitle(messages: unknown): string {
  const list = Array.isArray(messages) ? messages : []
  for (const message of list) {
    if ((message as AnyMessage)?.role !== "user") continue
    for (const part of partsOf(message as AnyMessage)) {
      if (part?.type === "text" && String(part.text).trim()) {
        const title = collapseWhitespace(String(part.text))
        return title.length > 60 ? `${title.slice(0, 57)}...` : title
      }
    }
  }
  return "Muse session"
}

const TITLE_EDGE_CHARS = new Set(["\"", "'", "`", "*", "_"])

export function sanitizeTitle(text: string): string | null {
  const line = text
    .split("\n")
    .map((l) => l.trim())
    .find(Boolean)
  if (!line) return null
  let start = 0
  let end = line.length
  while (start < end && TITLE_EDGE_CHARS.has(line[start])) start++
  while (end > start && TITLE_EDGE_CHARS.has(line[end - 1])) end--
  const cleaned = collapseWhitespace(line.slice(start, end))
  if (!cleaned) return null
  return cleaned.length > 80 ? `${cleaned.slice(0, 77)}...` : cleaned
}

/**
 * Ask Muse (ephemeral generate turn, no session binding) to summarize the
 * request as a one-line title. Only the request text plus our own minimal
 * instruction is sent — OpenCode's title prompt is never forwarded.
 * Returns null on any failure so callers can fall back locally.
 */
export async function generateTitle(requestText: string, connection: BridgeConnection): Promise<string | null> {
  const prompt = `${requestText.slice(0, 4000)}\n\nSummarize the request above as one short title line. Reply with only that line — no quotes, no preamble, no explanation.`
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), TITLE_TIMEOUT_MS)
  try {
    const text = await collectTurnText(
      connection,
      {
        protocol: 1,
        kind: "generate",
        system: null,
        tools: [],
        delta: [{ role: "user", parts: [{ type: "text", text: prompt }] }],
      },
      controller.signal,
    )
    return text === null ? null : sanitizeTitle(text)
  } catch {
    return null
  } finally {
    clearTimeout(timer)
  }
}
