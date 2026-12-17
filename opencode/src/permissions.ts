// Passive permission policy for sessions using this model, mirroring
// the Pi policy in ~/.pi/agent/pi-permissions.jsonc (2026-12-17):
// every tool call is allowed by default; only calls matching a
// sensitive/dangerous pattern below ask. Configured deny stays final
// (the hook is not invoked for deny), and a sensitive match asks even
// if config or a saved approval would allow it. This is a blocklist,
// not a sandbox: glob patterns match the whole shell command string /
// tool resource, so obfuscation can evade them.
//
// Deviations from Pi at the user's request (2026-12-17): reading an
// image is allowed (Pi asks), and file access under /tmp/opencode/
// is allowed even when a sensitive pattern would match. Screenshot
// capture itself is still intercepted: shell commands invoking grim /
// scrot / etc. ask, including when writing into /tmp/opencode/.

const READ_ASK_PATTERNS = [
  "*/.ssh/*", ".ssh/*",
  "*/.gnupg/*", ".gnupg/*",
  "*/.aws/*", ".aws/*",
  "*.env", "*.env.*",
  "*credentials*", "*secret*",
  "*.pem", "*.key", "*id_rsa*", "*id_ed25519*",
  "*/.config/proton-cal/*", ".config/proton-cal/*",
]

const EDIT_ASK_PATTERNS = [
  "*pi-permissions.jsonc",
  "*/.pi/*", ".pi/*",
  "*/.config/*", ".config/*",
  "*.bashrc", "*.zshrc", "*config.nu", "*env.nu",
  "/etc/*", "/usr/*", "/boot/*", "/var/*",
]

const SHELL_ASK_PATTERNS = [
  // Sensitive: screen, camera, mic, clipboard. Screenshot capture
  // asks even when the output lands in /tmp/opencode/.
  "*grim*", "*scrot*", "*maim*", "*spectacle*", "*gnome-screenshot*",
  "*flameshot*", "*ksnip*", "*screenshot*", "*wf-recorder*",
  "*x11grab*", "*/dev/video*", "*arecord*", "*parecord*",
  "*pw-record*", "*wl-paste*", "*xclip -o*", "*xsel*",
  // Sensitive: secrets in the command line.
  "*/.ssh/*", "*/.gnupg/*", "*/.aws/*", "*.env*", "*credentials*",
  "*secret*", "*.pem*", "*id_rsa*", "*id_ed25519*",
  "*proton-cal/session*", "*pi-permissions*", "*/etc/shadow*",
  "*/etc/sudoers*", "*.bash_history*", "*.zsh_history*",
  // Privilege escalation.
  "*sudo*", "*pkexec*", "*doas *",
  // Destructive filesystem / disk.
  "*rm -rf*", "*rm -fr*", "*rm -r *", "*rm --recursive*", "*shred*",
  "*dd if=*", "*mkfs*", "*wipefs*", "*fdisk*", "*parted*",
  "*truncate -s 0*", "*> /dev/sd*", "*> /dev/nvme*", "*chmod -R*",
  "*chmod 777*", "*chown -R*",
  // Destructive git.
  "*git reset --hard*", "*git clean -f*", "*git push --force*",
  "*git push -f*", "*git branch -D*",
  // System state / processes / packages.
  "*shutdown*", "*reboot*", "*poweroff*", "*systemctl stop*",
  "*systemctl disable*", "*systemctl mask*", "*systemctl --user stop*",
  "*systemctl --user disable*", "*kill -9*", "*killall*", "*pkill*",
  "*pacman -S*", "*pacman -R*", "*yay -S*", "*paru -S*", "*ufw *",
  "*iptables*", "*nft *",
  // Remote access / remote code execution.
  "*curl*|*sh*", "*wget*|*sh*", "*ssh *", "*scp *", "*nc -l*",
  "*ncat*", "*socat*",
]

// Pi's MCP ask patterns, applied to non-standard (MCP) action names.
const MCP_ASK_PATTERNS = ["*screenshot*", "*secret*", "*credential*"]

const STANDARD_ACTIONS = new Set([
  "read", "edit", "write", "glob", "grep", "list", "shell",
  "external_directory", "webfetch", "websearch", "question",
  "subagent", "skill", "execute", "codemode", "todowrite", "lsp",
])

const globCache = new Map<string, RegExp>()

function globMatches(pattern: string, value: string): boolean {
  let re = globCache.get(pattern)
  if (!re) {
    const body = pattern
      .split("")
      .map((ch) =>
        ch === "*" ? "[\\s\\S]*" : ch === "?" ? "[\\s\\S]" : ch.replace(/[.+^${}()|[\]\\]/g, "\\$&"),
      )
      .join("")
    re = new RegExp(`^${body}$`)
    globCache.set(pattern, re)
  }
  return re.test(value)
}

function matchesAny(patterns: string[], values: string[]): boolean {
  return values.some((value) => patterns.some((pattern) => globMatches(pattern, value)))
}

function isTmpOpencode(resource: string): boolean {
  const r = resource.replaceAll("\\", "/")
  return r === "/tmp/opencode" || r.startsWith("/tmp/opencode/")
}

export function enforcePermission(
  event: any,
  museSessions: ReadonlySet<string>,
): void {
  if (!museSessions.has(event.sessionID)) return
  if (event.effect === "deny") return
  const action = String(event.action ?? "")
  const resources: string[] = event.resources ?? []
  if (action === "doom_loop") {
    event.effect = "deny"
    event.message = "Muse model session: doom_loop denied (passive policy)"
    return
  }
  let ask = false
  if (action === "powershell") {
    ask = true
  } else if (action === "shell") {
    ask = matchesAny(SHELL_ASK_PATTERNS, resources)
  } else if (action === "read") {
    ask = resources.some(
      (r) => !isTmpOpencode(r) && matchesAny(READ_ASK_PATTERNS, [r]),
    )
  } else if (action === "edit" || action === "write") {
    ask = resources.some(
      (r) => !isTmpOpencode(r) && matchesAny(EDIT_ASK_PATTERNS, [r]),
    )
  } else if (!STANDARD_ACTIONS.has(action)) {
    ask = matchesAny(MCP_ASK_PATTERNS, [action])
  }
  event.effect = ask ? "ask" : "allow"
  if (ask) {
    event.message =
      `Muse model session: approval required for ${action} ` +
      "(passive policy; sensitive/dangerous pattern matched)"
  }
}