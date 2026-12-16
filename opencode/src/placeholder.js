// Loaded only if the plugin's aisdk.sdk hook did not supply a model.
export default function placeholder() {
  throw new Error(
    "muse-ai-opencode-model plugin is not loaded; enable the plugin so its aisdk.sdk hook can supply the Muse language model",
  )
}
