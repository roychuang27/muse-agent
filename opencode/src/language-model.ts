// LanguageModelV3 that speaks the delta protocol to the local bridge.
// Session ID and request kind arrive via model.request headers.

import { streamTurnEvents, type BridgeConnection, type BridgeEvent } from "../../shared/bridge-client.ts"
import { extractDelta } from "./delta.ts"
import { COMPACTION_SUMMARY, type SessionState, type ToolDef } from "../../shared/protocol.ts"
import { deriveTitle } from "./title.ts"

export interface BridgeDeps extends BridgeConnection {
  states: Map<string, SessionState>
}

function header(headers: Record<string, string> | undefined, name: string): string | undefined {
  if (!headers) return undefined
  for (const [key, value] of Object.entries(headers)) if (key.toLowerCase() === name) return value
  return undefined
}

function usage(promptChars: number, outputChars: number) {
  const input = Math.max(1, Math.round(promptChars / 4))
  const output = Math.max(1, Math.round(outputChars / 4))
  return {
    inputTokens: { total: input, noCache: input, cacheRead: 0, cacheWrite: 0 },
    outputTokens: { total: output, text: output, reasoning: 0 },
  }
}

export class MuseLanguageModel {
  readonly specificationVersion = "v3" as const
  readonly provider = "muse-opencode"
  readonly supportedUrls: Record<string, RegExp[]> = {}

  constructor(
    readonly modelId: string,
    private deps: BridgeDeps,
  ) {}

  private async *events(options: any): AsyncGenerator<BridgeEvent> {
    const sessionId = header(options.headers, "x-opencode-session-id") ?? "unknown-session"
    const kind = header(options.headers, "x-muse-request-kind") ?? "primary"
    const cwd = header(options.headers, "x-muse-cwd")
    const prompt = options.prompt ?? []

    // Title/compaction hooks normally intercept these; answer locally if not.
    if (kind === "title") {
      yield { type: "text", delta: deriveTitle(prompt) }
      yield { type: "done", text: deriveTitle(prompt), finishReason: "stop" }
      return
    }
    if (kind === "compaction") {
      yield { type: "text", delta: COMPACTION_SUMMARY }
      yield { type: "done", text: COMPACTION_SUMMARY, finishReason: "stop" }
      return
    }

    const tools: ToolDef[] | undefined = (options.tools ?? [])
      .filter((t: any) => t?.type === "function" && t.name)
      .map((t: any) => ({ name: t.name, description: t.description, inputSchema: t.inputSchema }))
    const prev = kind === "primary" ? this.deps.states.get(sessionId) : undefined
    const { system, tools: sendTools, delta, reset, nextState } = extractDelta(prev, prompt, tools.length ? tools : undefined)

    let completed = false
    let failed = false
    for await (const event of streamTurnEvents(
      this.deps,
      {
        protocol: 1,
        session_id: sessionId,
        kind,
        agent: header(options.headers, "x-muse-agent"),
        ...(cwd ? { cwd } : {}),
        system,
        tools: sendTools,
        delta,
        reset,
      },
      options.abortSignal,
    )) {
      if (event.type === "done") completed = true
      if (event.type === "error") failed = true
      yield event
    }
    // Advance delta state only after a completed turn, so a failed turn
    // can be resent without losing the delta.
    if (completed && !failed && kind === "primary") this.deps.states.set(sessionId, nextState)
  }

  async doGenerate(options: any) {
    const content: any[] = []
    let text = ""
    let finish = "stop"
    for await (const event of this.events(options)) {
      if (event.type === "text") text += event.delta
      else if (event.type === "tool_calls") {
        for (const call of event.calls)
          content.push({ type: "tool-call", toolCallId: call.id, toolName: call.name, input: JSON.stringify(call.input ?? {}) })
      } else if (event.type === "done") finish = event.finishReason
      else if (event.type === "error") throw new Error(event.message)
    }
    if (text) content.unshift({ type: "text", text })
    return {
      content,
      finishReason: { unified: finish === "tool-calls" ? "tool-calls" : "stop", raw: finish },
      usage: usage(JSON.stringify(options.prompt ?? []).length, text.length),
      warnings: [],
    }
  }

  async doStream(options: any) {
    const events = this.events(options)
    const promptChars = JSON.stringify(options.prompt ?? []).length
    const stream = new ReadableStream<any>({
      async start(controller) {
        controller.enqueue({ type: "stream-start", warnings: [] })
        let textOpen = false
        let outputChars = 0
        let finish = "stop"
        try {
          for await (const event of events) {
            if (event.type === "text" && event.delta) {
              if (!textOpen) {
                controller.enqueue({ type: "text-start", id: "text-1" })
                textOpen = true
              }
              outputChars += event.delta.length
              controller.enqueue({ type: "text-delta", id: "text-1", delta: event.delta })
            } else if (event.type === "tool_calls") {
              if (textOpen) {
                controller.enqueue({ type: "text-end", id: "text-1" })
                textOpen = false
              }
              for (const call of event.calls) {
                const input = JSON.stringify(call.input ?? {})
                controller.enqueue({ type: "tool-input-start", id: call.id, toolName: call.name })
                controller.enqueue({ type: "tool-input-delta", id: call.id, delta: input })
                controller.enqueue({ type: "tool-input-end", id: call.id })
                controller.enqueue({ type: "tool-call", toolCallId: call.id, toolName: call.name, input })
              }
              finish = "tool-calls"
            } else if (event.type === "done") {
              if (event.finishReason) finish = event.finishReason
            } else if (event.type === "error") {
              controller.enqueue({ type: "error", error: new Error(event.message) })
              finish = "error"
            }
          }
        } catch (error) {
          controller.enqueue({ type: "error", error })
          finish = "error"
        }
        if (textOpen) controller.enqueue({ type: "text-end", id: "text-1" })
        controller.enqueue({
          type: "finish",
          usage: usage(promptChars, outputChars),
          finishReason: { unified: finish === "tool-calls" ? "tool-calls" : finish === "error" ? "error" : "stop", raw: finish },
        })
        controller.close()
      },
    })
    return { stream }
  }
}
