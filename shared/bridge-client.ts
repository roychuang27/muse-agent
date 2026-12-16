// HTTP/SSE client for the local bridge's POST /v1/turns endpoint.

export interface BridgeConnection {
  bridgeUrl: string
  apiKey?: string
  fetchFn?: typeof fetch
  // Instrumentation hook (Pi provider contract): called with the
  // response after headers arrive, before the body is consumed.
  onResponse?: (response: Response) => void | Promise<void>
}

export type BridgeEvent =
  | { type: "text"; delta: string }
  | { type: "tool_calls"; calls: Array<{ id: string; name: string; input: unknown }> }
  | { type: "done"; text: string; finishReason: string; sideChatId?: string }
  | { type: "error"; message: string; code?: string }

async function postTurn(connection: BridgeConnection, payload: unknown, signal?: AbortSignal): Promise<Response> {
  const fetchFn = connection.fetchFn ?? fetch
  const base = connection.bridgeUrl.endsWith("/") ? connection.bridgeUrl.slice(0, -1) : connection.bridgeUrl
  let response: Response
  try {
    response = await fetchFn(`${base}/v1/turns`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        ...(connection.apiKey ? { authorization: `Bearer ${connection.apiKey}` } : {}),
      },
      body: JSON.stringify(payload),
      signal,
    })
  } catch (error) {
    throw new Error(`Muse bridge unreachable at ${connection.bridgeUrl}: ${error instanceof Error ? error.message : String(error)}`)
  }
  if (!response.ok || !response.body) {
    const detail = await response.text().catch(() => "")
    throw new Error(`Muse bridge at ${connection.bridgeUrl} returned ${response.status}: ${detail.slice(0, 300)}`)
  }
  await connection.onResponse?.(response)
  return response
}

// Parse one SSE block ("event: name" + "data: json" lines). Throws on
// malformed JSON; returns null for blocks without data or unknown events.
function parseSseBlock(block: string): BridgeEvent | null {
  let name = ""
  const dataLines: string[] = []
  for (const line of block.split("\n")) {
    if (line.startsWith("event:")) name = line.slice(6).trim()
    else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim())
  }
  if (!dataLines.length) return null
  const data = JSON.parse(dataLines.join("\n"))
  if (name === "text") return { type: "text", delta: String(data.delta ?? "") }
  if (name === "tool_calls") return { type: "tool_calls", calls: data.calls ?? [] }
  if (name === "done") return { type: "done", text: String(data.text ?? ""), finishReason: String(data.finishReason ?? "stop"), sideChatId: data.sideChatId }
  if (name === "error") return { type: "error", message: String(data.message ?? "bridge error"), code: data.code }
  return null
}

/** Stream one turn's events. An inline error event ends the stream; a
 * stream that ends without a done event yields a final error event. */
export async function* streamTurnEvents(
  connection: BridgeConnection,
  payload: unknown,
  signal?: AbortSignal,
): AsyncGenerator<BridgeEvent> {
  const response = await postTurn(connection, payload, signal)
  const reader = response.body!.getReader()
  const decoder = new TextDecoder()
  let buffer = ""
  let completed = false
  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      let index: number
      while ((index = buffer.indexOf("\n\n")) >= 0) {
        const block = buffer.slice(0, index)
        buffer = buffer.slice(index + 2)
        const event = parseSseBlock(block)
        if (!event) continue
        if (event.type === "done") completed = true
        yield event
        if (event.type === "error") return
      }
    }
    if (buffer.trim()) {
      const event = parseSseBlock(buffer)
      if (event) {
        if (event.type === "done") completed = true
        yield event
      }
    }
  } finally {
    reader.releaseLock()
  }
  if (!completed) yield { type: "error", message: "Muse bridge stream ended without a done event" }
}

/** Run one turn to completion and return its text (done text, else the
 * accumulated text deltas). Returns null if the bridge sent an error
 * event; malformed SSE blocks are ignored. Throws on fetch/HTTP failure. */
export async function collectTurnText(
  connection: BridgeConnection,
  payload: unknown,
  signal?: AbortSignal,
): Promise<string | null> {
  const response = await postTurn(connection, payload, signal)
  const body = await response.text()
  let doneText = ""
  let deltaText = ""
  for (const block of body.split("\n\n")) {
    let event: BridgeEvent | null
    try {
      event = parseSseBlock(block)
    } catch {
      continue
    }
    if (!event) continue
    if (event.type === "done") doneText = event.text
    else if (event.type === "text") deltaText += event.delta
    else if (event.type === "error") return null
  }
  return doneText || deltaText
}
