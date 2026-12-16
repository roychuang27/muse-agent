// Permission policy enforced for sessions using this model, mirroring
// the global OpenCode config rules so config edits or saved approvals
// cannot loosen it: default ask; inside ~/Vibe allow;
// webfetch/websearch allow. Configured deny stays final (the hook is
// not invoked for deny). The shell scanner does not evaluate
// external_directory for file arguments (live-verified), so shell
// command text is inspected for paths outside ~/Vibe; grep's resource
// is a regex, not a path.

const ALWAYS_ALLOW_ACTIONS = new Set(["webfetch", "websearch", "question"])
const FILE_ACTIONS = new Set(["read", "edit", "glob", "external_directory"])

export function resourceInsideVibe(resource: string, vibeRoot: string): boolean {
  const r = resource.replaceAll("\\", "/")
  if (r === "*" || r.startsWith("*/")) return false
  if (r === vibeRoot || r.startsWith(vibeRoot + "/")) return true
  if (r === "~/Vibe" || r.startsWith("~/Vibe/")) return true
  // Location-relative internal path (read/edit/glob resources).
  return (
    !r.startsWith("/") &&
    !r.startsWith("~") &&
    r !== ".." &&
    !r.startsWith("../") &&
    !r.includes("/../")
  )
}

const SHELL_SYSTEM_PREFIXES = ["/usr/bin/", "/bin/", "/usr/local/bin/", "/dev/null", "/dev/stdout", "/dev/stderr"]

// Path-like tokens in shell text: starting with ~, $HOME, or /, up to the
// next whitespace, quote, or shell separator. This is the one place a
// regex earns its keep: tokens can start mid-word (e.g. --file=/etc/x).
const SHELL_PATH_TOKEN = /(?:~|\$HOME|\/)[^\s'";|&<>()]*/g

// `cd ..` (bare parent, no slash) is the one outside move the path-token
// scan below cannot see; `cd ~/...`, `cd /...`, and `cd ../...` are all
// caught by the token/parent checks.
// Word/separator split for shell text (whitespace, ;, |, &).
const SHELL_WORD_SEPARATOR = /[\s;|&]+/

function cdToParent(command: string): boolean {
  const words = command.split(SHELL_WORD_SEPARATOR)
  for (let i = 0; i + 1 < words.length; i++) {
    if (words[i] === "cd" && words[i + 1] === "..") return true
  }
  return false
}

// A ../ segment at the start of the command or right after whitespace,
// a quote, or `=` (e.g. cat ../x, --file=../x).
function hasParentTraversal(command: string): boolean {
  for (let i = command.indexOf("../"); i >= 0; i = command.indexOf("../", i + 1)) {
    if (i === 0 || " \t\n\r'\"=".includes(command[i - 1])) return true
  }
  return false
}

export function shellCommandOutsideVibe(command: string, vibeRoot: string): boolean {
  if (cdToParent(command)) return true
  for (const raw of command.match(SHELL_PATH_TOKEN) ?? []) {
    let token = raw
    while (token && ":.,".includes(token[token.length - 1])) token = token.slice(0, -1)
    if (SHELL_SYSTEM_PREFIXES.some((prefix) => token === prefix || token.startsWith(prefix))) continue
    if (resourceInsideVibe(token, vibeRoot)) continue
    return true
  }
  return hasParentTraversal(command)
}

// .env / .env.<suffix> basenames ask, except the shareable .env.example.
function isEnvFile(resource: string): boolean {
  const base = resource.slice(resource.lastIndexOf("/") + 1)
  if (base === ".env") return true
  return base.startsWith(".env.") && base.length > ".env.".length && base !== ".env.example"
}

export function enforcePermission(
  event: any,
  museSessions: ReadonlySet<string>,
  vibeRoot = `${process.env.HOME ?? ""}/Vibe`,
): void {
  if (!museSessions.has(event.sessionID)) return
  if (event.effect === "deny") return
  const resources: string[] = event.resources ?? []
  let allowed = false
  if (ALWAYS_ALLOW_ACTIONS.has(event.action)) {
    allowed = true
  } else if (event.action === "grep") {
    allowed = true
  } else if (event.action === "shell") {
    allowed = resources.every((cmd) => !shellCommandOutsideVibe(cmd, vibeRoot))
  } else if (FILE_ACTIONS.has(event.action)) {
    allowed =
      resources.length > 0 &&
      resources.every((r) => resourceInsideVibe(r, vibeRoot)) &&
      !(event.action === "read" && resources.some(isEnvFile))
  }
  event.effect = allowed ? "allow" : "ask"
  if (!allowed) {
    event.message =
      `Muse model session: approval required for ${event.action} ` +
      "(default ask; ~/Vibe and web allowed)"
  }
}
