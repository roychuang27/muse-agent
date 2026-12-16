// muse-ai-opencode-model: Muse as a native OpenCode language model.
// Thin setup wiring only; behavior lives in the sibling modules:
// registration (provider/model), hooks (session/permission/title/
// compaction/retry), language-model (delta protocol via ../../shared/),
// delta/message-parts, permissions, title; protocol/hash/bridge-client live in ../../shared/ and are shared with the Pi extension.

import { registerHooks } from "./hooks.ts"
import type { SessionState } from "../../shared/protocol.ts"
import { registerIntegration, registerModel, registerProvider, registerSdkHook } from "./registration.ts"

export default {
  id: "muse-ai-opencode-model",
  async setup(ctx: any) {
    const options = ctx.options ?? {}
    const bridgeUrl = String(options.bridgeUrl ?? "http://127.0.0.1:8788")
    const apiKey = options.apiKey ? String(options.apiKey) : undefined
    const states = new Map<string, SessionState>()
    const museSessions = new Set<string>()
    const deps = { bridgeUrl, apiKey, states, museSessions }

    await registerIntegration(ctx)
    await registerProvider(ctx)
    await registerModel(ctx)
    await registerSdkHook(ctx, deps)
    await registerHooks(ctx, deps)
  },
}
