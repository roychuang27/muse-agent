#!/bin/sh
# Install the Muse delta bridge as a systemd user service with socket
# activation: systemd listens on 127.0.0.1:8788 and starts
# muse-bridge.service on the first client connection (Pi/OpenCode).
# The service then stays up; stopping it leaves the socket listening,
# so the next connection starts it again. To turn the bridge fully
# off: systemctl --user stop muse-bridge.socket muse-bridge.service
#
# Usage: systemd/install.sh [--no-enable]
#   --no-enable  install units + env file only (e.g. while a manually
#                started bridge still owns port 8788)
# Env: MUSE_BRIDGE_PYTHON overrides the interpreter (must be the
# muse-cli interpreter; the bridge imports the muse-cli package).
set -eu

repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
python=${MUSE_BRIDGE_PYTHON:-"$HOME/.local/share/uv/tools/muse-cli/bin/python"}
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
env_dir="${XDG_CONFIG_HOME:-$HOME/.config}/muse-bridge"

if [ ! -x "$python" ]; then
    echo "error: muse-cli python not found at $python" >&2
    echo "set MUSE_BRIDGE_PYTHON to the interpreter that has muse-cli" >&2
    exit 1
fi

mkdir -p "$unit_dir" "$env_dir"
for unit in muse-bridge.socket muse-bridge.service; do
    sed -e "s|__REPO__|$repo|g" -e "s|__PYTHON__|$python|g" \
        "$repo/systemd/$unit" > "$unit_dir/$unit"
    echo "installed $unit_dir/$unit"
done

if [ ! -f "$env_dir/env" ]; then
    cat > "$env_dir/env" <<'EOF'
# Muse delta bridge settings (read by muse-bridge.service).
# vibe-panel's Muse Bridge tab rewrites this file on Save Settings.
MUSE_BRIDGE_TIMEOUT=300
MUSE_BRIDGE_MAX_CONCURRENT=8
MUSE_BRIDGE_ALLOW_TOOLS=all
EOF
    echo "installed $env_dir/env"
fi

systemctl --user daemon-reload

if [ "${1:-}" = "--no-enable" ]; then
    echo "units installed, not enabled. When port 8788 is free:"
    echo "  systemctl --user enable --now muse-bridge.socket"
    exit 0
fi

# Enable the socket (not the service): the service starts on the
# first connection. If something already owns 8788 the socket cannot
# bind yet; enable it anyway so it takes over at next login, and say so.
systemctl --user enable muse-bridge.socket
if systemctl --user start muse-bridge.socket; then
    echo "muse-bridge.socket listening on 127.0.0.1:8788;"
    echo "the bridge service starts on the first Pi/OpenCode connection."
else
    echo "warning: muse-bridge.socket enabled but could not bind" >&2
    echo "127.0.0.1:8788 (another bridge is probably running)." >&2
    echo "Stop that bridge, then: systemctl --user start muse-bridge.socket" >&2
    exit 1
fi
systemctl --user --no-pager status muse-bridge.socket muse-bridge.service || true