// Provider/model/integration registration. Pattern validated against
// OpenCode 2.5.1 (see docs/DESIGN.md).

import { MuseLanguageModel, type BridgeDeps } from "./language-model.ts"

export const PROVIDER_ID = "muse-opencode"
export const MODEL_ID = "muse"

export const MODEL_RECORD = {
  id: MODEL_ID,
  modelID: MODEL_ID,
  providerID: PROVIDER_ID,
  name: "Muse",
  family: "muse",
  capabilities: {
    tools: true,
    temperature: false,
    input: ["text", "image", "pdf", "audio", "video"],
    output: ["text"],
  },
  // Effectively infinite context: the bound Muse side chat holds the
  // real context, so OpenCode auto-compaction must never trigger on size.
  limit: { context: 1_000_000_000_000, output: 16384 },
  cost: [{ input: 0, output: 0, cache: { read: 0, write: 0 } }],
  variants: [] as unknown[],
  time: { released: 1767225600000 },
  status: "active",
  enabled: true,
}

export async function registerIntegration(ctx: any): Promise<void> {
  await ctx.integration.transform((editor: any) => {
    editor.update(PROVIDER_ID, (integration: any) => {
      integration.id = PROVIDER_ID
      integration.name = "Muse (OpenCode)"
    })
    editor.method.update({
      integrationID: PROVIDER_ID,
      method: {
        id: "muse-local",
        type: "external",
        label: "Local Muse bridge",
        form: [
          {
            key: "confirmed",
            type: "boolean",
            title: "Use local Muse",
            description: "Muse runs through the local bridge; nothing is stored by OpenCode.",
            default: true,
          },
        ],
      },
    })
  })
}

export async function registerProvider(ctx: any): Promise<void> {
  const pkg = `aisdk:${new URL("./placeholder.js", import.meta.url).href}`
  await ctx.provider.transform((editor: any) => {
    editor.update(PROVIDER_ID, (p: any) => {
      p.id = PROVIDER_ID
      p.name = "Muse (OpenCode)"
      p.package = pkg
      // "enabled", not "auto": auto waits for a connection and the
      // model stays unavailable.
      p.activation = "enabled"
      p.integrationID = PROVIDER_ID
      p.description = "Muse agent as a native OpenCode language model (delta protocol)"
      p.settings = { ...p.settings, cache: { ...p.settings?.cache, warming: false } }
    })
    editor.models.set(PROVIDER_ID, [{ ...MODEL_RECORD }])
  })
}

export async function registerModel(ctx: any): Promise<void> {
  await ctx.model.transform((editor: any) => {
    editor.update(PROVIDER_ID, MODEL_ID, (m: any) => Object.assign(m, structuredClone(MODEL_RECORD)))
  })
}

// Supply the real LanguageModelV3 when OpenCode asks the aisdk layer for
// this provider's model; placeholder.js only loads if this hook is absent.
export async function registerSdkHook(ctx: any, deps: BridgeDeps): Promise<void> {
  await ctx.aisdk.hook("sdk", (event: any) => {
    if (event.model?.providerID !== PROVIDER_ID) return
    event.sdk = {
      languageModel: (modelId: string) => new MuseLanguageModel(modelId, deps),
    }
  })
}
