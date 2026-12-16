// Conversion of OpenCode prompt messages into delta entries:
// user text/file parts and tool-result batches.

import type { DeltaEntry, FilePart } from "../../shared/protocol.ts"

export type AnyMessage = { role: string; content: unknown }

export function partsOf(message: AnyMessage): any[] {
  if (typeof message.content === "string") return [{ type: "text", text: message.content }]
  return Array.isArray(message.content) ? message.content : []
}

function toBase64(data: unknown): { dataBase64?: string; url?: string } {
  if (typeof data === "string") {
    // Strip a data: URL header ("data:<media>;base64,") if present.
    const marker = ";base64,"
    const at = data.startsWith("data:") ? data.indexOf(marker) : -1
    const media = at > 5 ? data.slice(5, at) : ""
    if (at > 5 && !media.includes(";")) return { dataBase64: data.slice(at + marker.length) }
    return { dataBase64: data }
  }
  if (data instanceof Uint8Array) {
    let binary = ""
    for (let i = 0; i < data.length; i += 0x8000) {
      binary += String.fromCharCode(...data.subarray(i, i + 0x8000))
    }
    return { dataBase64: btoa(binary) }
  }
  if (data instanceof URL) return { url: data.href }
  return {}
}

function filePart(part: any): FilePart {
  return {
    type: "file",
    mediaType: part.mediaType ?? "application/octet-stream",
    filename: part.filename,
    ...toBase64(part.data),
  }
}

const TARGET_KEYS = ["path", "filePath", "file_path", "file", "command", "pattern", "query", "url", "name", "id"]

// Map toolCallId -> the call's main target (path/command/...) so tool
// results crossing the bridge say what they acted on.
export function toolTargets(prompt: AnyMessage[]): Map<string, string> {
  const targets = new Map<string, string>()
  for (const message of prompt) {
    for (const part of partsOf(message)) {
      if (part?.type !== "tool-call" || !part.toolCallId) continue
      const input = part.input && typeof part.input === "object" ? part.input : {}
      for (const key of TARGET_KEYS) {
        if (typeof input[key] === "string" && input[key]) {
          targets.set(part.toolCallId, input[key])
          break
        }
      }
    }
  }
  return targets
}

function resultOutput(output: any): { text: string; isError: boolean; files: FilePart[] } {
  if (!output || typeof output !== "object") return { text: String(output ?? ""), isError: false, files: [] }
  switch (output.type) {
    case "text":
      return { text: String(output.value ?? ""), isError: false, files: [] }
    case "json":
      return { text: JSON.stringify(output.value ?? null), isError: false, files: [] }
    case "error-text":
      return { text: String(output.value ?? ""), isError: true, files: [] }
    case "error-json":
      return { text: JSON.stringify(output.value ?? null), isError: true, files: [] }
    case "execution-denied":
      return { text: output.reason ? `Execution denied: ${output.reason}` : "Execution denied by user.", isError: true, files: [] }
    case "content": {
      const texts: string[] = []
      const files: FilePart[] = []
      for (const item of output.value ?? []) {
        if (item?.type === "text") texts.push(String(item.text ?? ""))
        else if (item?.type === "file-data" || item?.type === "image-data")
          files.push({ type: "file", mediaType: item.mediaType ?? "application/octet-stream", filename: item.filename, dataBase64: item.data })
        else if (item?.type === "file-url" || item?.type === "image-url")
          files.push({ type: "file", mediaType: item.mediaType ?? "application/octet-stream", url: item.url })
        else if (item) texts.push(JSON.stringify(item))
      }
      return { text: texts.join("\n"), isError: false, files }
    }
    default:
      return { text: JSON.stringify(output), isError: false, files: [] }
  }
}

export function toDeltaEntries(messages: AnyMessage[], targets: Map<string, string>): DeltaEntry[] {
  const delta: DeltaEntry[] = []
  for (const message of messages) {
    if (message.role === "user") {
      const parts: Array<{ type: "text"; text: string } | FilePart> = []
      for (const part of partsOf(message)) {
        if (part?.type === "text" && part.text) parts.push({ type: "text", text: String(part.text) })
        else if (part?.type === "file") parts.push(filePart(part))
      }
      if (parts.length) delta.push({ role: "user", parts })
    } else if (message.role === "tool") {
      const results = []
      for (const part of partsOf(message)) {
        if (part?.type !== "tool-result") continue
        const { text, isError, files } = resultOutput(part.output)
        results.push({
          toolCallId: String(part.toolCallId ?? ""),
          toolName: String(part.toolName ?? "tool"),
          target: targets.get(part.toolCallId),
          output: text,
          isError,
          ...(files.length ? { files } : {}),
        })
      }
      if (results.length) delta.push({ role: "tool", results })
    }
    // Assistant messages are skipped: Muse already has its own replies.
  }
  return delta
}
