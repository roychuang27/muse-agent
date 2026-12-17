// Pi extension: Muse as a native Pi model over the delta bridge.
// Each Pi session binds to its own Muse side chat; system prompt,
// tools, and history are not resent. Install by symlinking this
// directory to ~/.pi/agent/extensions/muse-pi (auto-discovered,
// /reload-able) or run with: pi -e /path/to/pi/index.ts
// Env: MUSE_BRIDGE_URL (default http://127.0.0.1:8788),
//      MUSE_BRIDGE_API_KEY (only for non-loopback bridges).

import {
  collapseSystemMessages,
  createAssistantMessageEventStream,
  getCurrentSystemPrompt,
  getCurrentTools,
} from "@earendil-works/pi-ai"
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent"
import { COMPACTION_SUMMARY, type SessionState } from "../shared/protocol.ts"
import { makeStreamSimple } from "./src/stream.ts"

export default function (pi: ExtensionAPI) {
  const states = new Map<string, SessionState>()
  const current: { id?: string; cwd?: string } = {}
  const capture = (ctx: any) => {
    current.id = ctx.sessionManager?.getSessionId?.() ?? current.id
    current.cwd = ctx.cwd ?? current.cwd
  }
  pi.on("session_start", (_event: any, ctx: any) => capture(ctx))
  pi.on("before_agent_start", (_event: any, ctx: any) => capture(ctx))

  // Compaction: the bound side chat keeps the real context, so Pi only
  // needs the placeholder summary (mirrors the OpenCode plugin). Only
  // intercept when this provider is the active model.
  pi.on("session_before_compact", (event: any, ctx: any) => {
    if (ctx.model?.provider !== "muse-pi") return
    return {
      compaction: {
        summary: COMPACTION_SUMMARY,
        firstKeptEntryId: event.preparation.firstKeptEntryId,
        tokensBefore: event.preparation.tokensBefore,
      },
    }
  })

  pi.registerProvider("muse-pi", {
    name: "Muse (dedicated side chat)",
    baseUrl: process.env.MUSE_BRIDGE_URL ?? "http://127.0.0.1:8788",
    // Pi hides providers without configured auth; loopback bridge
    // needs no key, so fall back to a dummy literal.
    apiKey: process.env.MUSE_BRIDGE_API_KEY ?? "local",
    api: "muse-delta",
    models: [
      {
        id: "muse",
        name: "Muse (dedicated side chat)",
        reasoning: false,
        input: ["text", "image"],
        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
        // Effectively infinite: the bound Muse side chat holds the real
        // context, so Pi auto-compaction must never trigger on size.
        // (settings.json also has compaction.enabled=false.)
        contextWindow: 1_000_000_000_000,
        maxTokens: 16384,
      },
    ],
    streamSimple: makeStreamSimple({
      bridgeUrl: process.env.MUSE_BRIDGE_URL ?? "http://127.0.0.1:8788",
      apiKey: process.env.MUSE_BRIDGE_API_KEY,
      states,
      session: () => current,
      createStream: createAssistantMessageEventStream,
      collapse: collapseSystemMessages,
      systemPrompt: getCurrentSystemPrompt,
      tools: getCurrentTools,
    }),
  })
}
