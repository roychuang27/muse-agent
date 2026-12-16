// Pi streamSimple implementation speaking the delta protocol to the
// local bridge. Pi runtime helpers are injected by index.ts so this
// module stays importable (and testable) without the Pi packages.

import { streamTurnEvents } from "../../shared/bridge-client.ts"
import type { SessionState } from "../../shared/protocol.ts"
import { extractPiDelta } from "./pi-delta.ts"

export interface PiStreamDeps {
  bridgeUrl: string
  apiKey?: string
  fetchFn?: typeof fetch
  states: Map<string, SessionState>
  session: () => { id?: string; cwd?: string }
  createStream: () => { push: (event: any) => void; end: () => void }
  collapse: (context: any) => any
  systemPrompt: (messages: any[]) => string
  tools: (messages: any[]) => any[]
}

function usage(inputChars: number, outputChars: number) {
  const input = Math.max(1, Math.round(inputChars / 4))
  const output = Math.max(1, Math.round(outputChars / 4))
  return {
    input,
    output,
    cacheRead: 0,
    cacheWrite: 0,
    totalTokens: input + output,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
  }
}

function callArguments(input: unknown): Record<string, any> {
  if (input && typeof input === "object" && !Array.isArray(input)) return input as Record<string, any>
  if (typeof input === "string") {
    try {
      const parsed = JSON.parse(input)
      if (parsed && typeof parsed === "object") return parsed
    } catch {}
  }
  return {}
}

export function makeStreamSimple(deps: PiStreamDeps) {
  let fallbackId: string | undefined

  return (model: any, context: any, options?: any) => {
    const stream = deps.createStream()
    const output: any = {
      role: "assistant",
      content: [],
      api: model.api,
      provider: model.provider,
      model: model.id,
      usage: usage(0, 0),
      stopReason: "pending",
      timestamp: Date.now(),
    }

    void (async () => {
      let textIndex = -1
      let outputChars = 0
      let callCount = 0
      let finishReason = "stop"
      const closeText = () => {
        if (textIndex < 0) return
        stream.push({ type: "text_end", contentIndex: textIndex, content: output.content[textIndex].text, partial: output })
        textIndex = -1
      }
      try {
        const transcript = deps.collapse(context)
        const system = deps.systemPrompt(transcript.messages) ?? ""
        const tools = (deps.tools(transcript.messages) ?? []).map((t: any) => ({
          name: t.name,
          description: t.description,
          inputSchema: t.parameters,
        }))
        const sess = deps.session()
        if (!fallbackId) fallbackId = globalThis.crypto?.randomUUID?.() ?? String(Date.now())
        const sessionId = "pi:" + (options?.sessionId ?? sess.id ?? fallbackId)
        const prev = deps.states.get(sessionId)
        const result = extractPiDelta(prev, { system, tools, messages: transcript.messages })
        let payload: any = {
          protocol: 1,
          session_id: sessionId,
          kind: "primary",
          harness: "pi",
          agent: "pi",
          ...(sess.cwd ? { cwd: sess.cwd } : {}),
          system: result.system,
          tools: result.tools,
          delta: result.delta,
          reset: result.reset,
        }
        if (options?.onPayload) {
          const replacement = await options.onPayload(payload, model)
          if (replacement !== undefined) payload = replacement
        }
        const inputChars = JSON.stringify(payload).length
        stream.push({ type: "start", partial: output })
        let completed = false
        for await (const event of streamTurnEvents(
          {
            bridgeUrl: deps.bridgeUrl,
            apiKey: deps.apiKey,
            fetchFn: deps.fetchFn,
            onResponse: options?.onResponse
              ? (response: Response) =>
                  options.onResponse({ status: response.status, headers: Object.fromEntries(response.headers) }, model)
              : undefined,
          },
          payload,
          options?.signal,
        )) {
          await options?.onProviderStreamEvent?.(event, model)
          if (event.type === "text" && event.delta) {
            if (textIndex < 0) {
              output.content.push({ type: "text", text: "" })
              textIndex = output.content.length - 1
              stream.push({ type: "text_start", contentIndex: textIndex, partial: output })
            }
            output.content[textIndex].text += event.delta
            outputChars += event.delta.length
            stream.push({ type: "text_delta", contentIndex: textIndex, delta: event.delta, partial: output })
          } else if (event.type === "tool_calls") {
            closeText()
            for (const call of event.calls) {
              const args = callArguments(call.input)
              const block = { type: "toolCall", id: call.id, name: call.name, arguments: args }
              output.content.push(block)
              const index = output.content.length - 1
              const argsJson = JSON.stringify(args)
              outputChars += argsJson.length
              callCount++
              stream.push({ type: "toolcall_start", contentIndex: index, partial: output })
              stream.push({ type: "toolcall_delta", contentIndex: index, delta: argsJson, partial: output })
              stream.push({ type: "toolcall_end", contentIndex: index, toolCall: block, partial: output })
            }
          } else if (event.type === "done") {
            completed = true
            if (event.finishReason) finishReason = event.finishReason
          } else if (event.type === "error") {
            throw new Error(event.message)
          }
        }
        if (options?.signal?.aborted) throw new Error("Request was aborted")
        if (!completed) throw new Error("Muse bridge stream ended without a done event")
        closeText()
        output.usage = usage(inputChars, outputChars)
        output.stopReason = callCount ? "toolUse" : finishReason === "length" ? "length" : "stop"
        // Advance delta state only after a completed turn, so a failed
        // turn can be resent without losing the delta.
        deps.states.set(sessionId, result.nextState)
        stream.push({ type: "done", reason: output.stopReason, message: output })
        stream.end()
      } catch (error) {
        closeText()
        output.stopReason = options?.signal?.aborted ? "aborted" : "error"
        output.errorMessage = error instanceof Error ? error.message : String(error)
        stream.push({ type: "error", reason: output.stopReason, error: output })
        stream.end()
      }
    })()

    return stream
  }
}
