// Wire types for the delta protocol spoken to the local bridge,
// plus the compaction placeholder shared by delta extraction and hooks.

export const COMPACTION_SUMMARY =
  "[Earlier conversation compacted. The full context is held by the bound Muse side chat; continue from the latest message.]"

export interface FilePart {
  type: "file"
  mediaType: string
  filename?: string
  dataBase64?: string
  url?: string
}

export type DeltaEntry =
  | { role: "user"; parts: Array<{ type: "text"; text: string } | FilePart> }
  | {
      role: "tool"
      results: Array<{
        toolCallId: string
        toolName: string
        target?: string
        output: string
        isError: boolean
        files?: FilePart[]
      }>
    }

export interface ToolDef {
  name: string
  description?: string
  inputSchema: unknown
}

export interface SessionState {
  hashes: string[]
  systemHash?: string
  toolsHash?: string
  compacted?: boolean
}

export interface DeltaResult {
  system: string | null
  tools: ToolDef[] | null
  delta: DeltaEntry[]
  reset: boolean
  nextState: SessionState
}
