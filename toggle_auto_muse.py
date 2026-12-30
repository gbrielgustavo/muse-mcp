"""Toggle proactive Muse delegation rules in Codex and Antigravity global instructions.

Usage:
    python toggle_auto_muse.py on
    python toggle_auto_muse.py off
    python toggle_auto_muse.py status
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

START_MARKER = "<!-- MUSE_AUTO_DELEGATE_START -->"
END_MARKER = "<!-- MUSE_AUTO_DELEGATE_END -->"

RULE_BLOCK = f"""{START_MARKER}
## Optional Delegation to `run_muse_task` (Muse Ember 1.1)
Delegate to `run_muse_task` **only when appropriate** (for cost/quota offloading on well-scoped work, not harder reasoning):
- **Good fits**: routine bounded coding/CLI/data-analysis subtasks with clear specs; parallel read-only code reviews/audits (`read_only=true`); high-volume multi-file scans; structured data extraction & long-text processing (1M context, ultra-cheap cached input); simple/batch image inspection via `images`.
- **Keep local (do not delegate)**: hard math or tricky terminal/bug-fixing, ambiguous/exploratory debugging, architecture decisions, subtle code reviews, quick 1-2 line edits, native video/audio/PDF tasks, tight interactive back-and-forth, or final verification.
- Always include exact relative spec/reference file paths inside `cwd` (or inline untracked spec details when using a temp worktree).
- If a Git repo is dirty, do not audit it yourself to bypass Muse; ask the user to confirm a temporary `wip:` checkpoint commit (and offer `git reset --soft HEAD~1` after) or use a clean worktree.
- Always respect `run_muse_task`'s guards (clean Git repo when in Git, max 5 concurrent runs, one writer per `cwd`) and review `git diff` / run tests afterward instead of trusting `status: "ok"` alone.
{END_MARKER}"""

HOME = Path.home()
TARGETS: list[tuple[str, Path]] = [
    ("Codex", HOME / ".codex" / "AGENTS.md"),
    ("Antigravity", HOME / ".gemini" / "GEMINI.md"),
    ("Claude Code", HOME / ".claude" / "CLAUDE.md"),
]

BLOCK_RE = re.compile(
    rf"\n*{re.escape(START_MARKER)}.*?{re.escape(END_MARKER)}\n*",
    flags=re.DOTALL,
)


def is_enabled(path: Path) -> bool:
    if not path.exists():
        return False
    text = path.read_text(encoding="utf-8")
    return START_MARKER in text and END_MARKER in text


def enable(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        text = path.read_text(encoding="utf-8")
        cleaned = BLOCK_RE.sub("\n\n", text).rstrip()
        updated = f"{cleaned}\n\n{RULE_BLOCK}\n" if cleaned else f"{RULE_BLOCK}\n"
    else:
        updated = f"{RULE_BLOCK}\n"
    path.write_text(updated, encoding="utf-8")


def disable(path: Path) -> None:
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8")
    if START_MARKER not in text:
        return
    cleaned = BLOCK_RE.sub("\n\n", text).strip()
    path.write_text(f"{cleaned}\n" if cleaned else "", encoding="utf-8")


def show_status() -> None:
    for name, path in TARGETS:
        state = "ON" if is_enabled(path) else "OFF"
        exists = "exists" if path.exists() else "missing"
        print(f"{name:12s}: {state:3s}  ({path}, {exists})")


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("on", "off", "status"):
        print("Usage: python toggle_auto_muse.py <on|off|status>")
        return 1

    action = argv[1]
    if action == "on":
        for _, path in TARGETS:
            enable(path)
    elif action == "off":
        for _, path in TARGETS:
            disable(path)

    show_status()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
