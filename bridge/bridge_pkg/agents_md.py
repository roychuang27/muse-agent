"""AGENTS.md chain loading."""
from pathlib import Path


def load_agents_blocks(cwd, home=None):
    """Return (text, file_count): AGENTS.md contents to inject ahead of
    the system prompt on first sight / content change. Sources, in
    order: ~/.config/opencode/AGENTS.md, then every AGENTS.md from
    $HOME down to `cwd` (deduped by resolved path)."""
    home = Path(home).expanduser() if home else Path.home()
    paths = []

    def add(path):
        try:
            resolved = path.resolve()
        except OSError:
            return
        if resolved not in paths and path.is_file():
            paths.append(resolved)

    add(home / ".config" / "opencode" / "AGENTS.md")
    if cwd:
        start = Path(cwd).expanduser()
        if start.is_file():
            start = start.parent
        chain = []
        current = start
        while True:
            chain.append(current / "AGENTS.md")
            if current == home or current.parent == current:
                break
            current = current.parent
        for path in reversed(chain):
            add(path)
    blocks = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            blocks.append(f"Local instructions from AGENTS.md ({path}):\n{text}")
    return "\n\n".join(blocks), len(blocks)
