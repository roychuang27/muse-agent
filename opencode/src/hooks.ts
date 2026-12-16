// Session hooks: request headers + Muse-session tracking, permission
// enforcement, title, compaction placeholder, and no-retry.

import type { BridgeConnection } from "../../shared/bridge-client.ts"
import { enforcePermission } from "./permissions.ts"
import { COMPACTION_SUMMARY, type SessionState } from "../../shared/protocol.ts"
import { PROVIDER_ID } from "./registration.ts"
import { deriveTitle, firstUserText, generateTitle } from "./title.ts"

export interface HookDeps extends BridgeConnection {
  states: Map<string, SessionState>
  museSessions: Set<string>
}

export async function registerHooks(ctx: any, deps: HookDeps): Promise<void> {
  const { states, museSessions } = deps

  await ctx.session.hook(
    "model.request",
    (ev: any) => {
      if (ev.sessionID && ev.kind !== "title" && ev.kind !== "compaction") museSessions.add(ev.sessionID)
      ev.headers = ev.headers ?? {}
      ev.headers["x-opencode-session-id"] = ev.sessionID
      ev.headers["x-muse-request-kind"] = ev.kind
      ev.headers["x-muse-agent"] = ev.agent
      const cwd = ctx.location?.directory
      if (cwd) ev.headers["x-muse-cwd"] = cwd
    },
    { providerID: PROVIDER_ID },
  )

  // Enforce the permission policy in Muse-model sessions under any
  // agent. Guarded so a host without the permission hook still loads
  // the model provider; global config rules then govern alone.
  try {
    await ctx.permission?.hook?.("evaluate", async (event: any) => {
      enforcePermission(event, museSessions)
    })
  } catch (error) {
    console.error("muse-ai-opencode-model: permission hook unavailable", error)
  }

  // Title: send only the user request to Muse (ephemeral generate
  // turn) and ask for a one-line summary. OpenCode's own title prompt
  // is never forwarded. Falls back to a local heuristic on failure.
  await ctx.session.hook("title", async (input: any) => {
    if (input.model?.providerID !== PROVIDER_ID) return
    const requestText = firstUserText(input.messages)
    const titled = requestText ? await generateTitle(requestText, deps) : null
    input.result = titled ?? deriveTitle(input.messages)
  })

  // The bound Muse side chat holds the real context; compaction only
  // needs a placeholder so OpenCode can trim its own history.
  await ctx.session.hook("compaction", (input: any) => {
    if (input.model?.providerID !== PROVIDER_ID) return
    input.result = { summary: COMPACTION_SUMMARY }
    const state = states.get(input.sessionID)
    states.set(input.sessionID, { hashes: state?.hashes ?? [], systemHash: state?.systemHash, toolsHash: state?.toolsHash, compacted: true })
  })

  // A replayed turn would duplicate the message in the side chat.
  await ctx.session.hook(
    "retry",
    (ev: any) => {
      ev.decision = { retry: false }
    },
    { providerID: PROVIDER_ID },
  )
}
