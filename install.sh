#!/usr/bin/env bash
# Installs or uninstalls the muse-mcp server for Antigravity, Claude Code, and Codex/ChatGPT.
#
# Examples:
#   ./install.sh
#   ./install.sh --targets antigravity,claude,codex --auto-delegate on
#   ./install.sh --targets claude --dry-run
#   ./install.sh --uninstall --targets all --auto-delegate off --remove-dir

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

if command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="python3"
elif command -v python >/dev/null 2>&1; then
    PYTHON_BIN="python"
else
    echo "[error] Python 3.11+ is required on PATH. Install Python and try again." >&2
    exit 1
fi

exec "$PYTHON_BIN" "$SCRIPT_DIR/install.py" "$@"
