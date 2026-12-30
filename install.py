"""Portable installer/uninstaller for muse-mcp (Antigravity, Claude Code, Codex/ChatGPT).

Uses only the Python standard library. Creates timestamped backups before modifying
existing client config files and validates JSON/TOML output before writing.

Examples:
    python install.py
    python install.py --targets antigravity,claude,codex --auto-delegate on
    python install.py --targets claude --dry-run
    python install.py --uninstall --targets all
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

SERVER_NAME = "muse-mcp"
SCRIPT_DIR = Path(__file__).resolve().parent
SERVER_FILES = (
    "server.py",
    "test_server.py",
    "toggle_auto_muse.py",
    "requirements.txt",
    "README.md",
)

ALL_TARGETS = ("antigravity", "claude", "codex")
DEFAULT_TIMEOUT_SEC = 1860  # 60s buffer over server.py's 1800s max
DEFAULT_STARTUP_TIMEOUT_SEC = 30

CODEX_SECTION_RE = re.compile(
    rf"(?ms)^\[mcp_servers\.{re.escape(SERVER_NAME)}\][ \t]*\r?\n.*?(?=^\[|\Z)"
)


def timestamp() -> str:
    return dt.datetime.now().strftime("%Y%m%d_%H%M%S")


def backup_file(path: Path, dry_run: bool) -> Path | None:
    if not path.exists():
        return None
    backup = path.with_name(f"{path.name}.bak.{timestamp()}")
    if not dry_run:
        shutil.copy2(path, backup)
    return backup


def parse_targets(raw: str) -> list[str]:
    text = raw.strip().lower()
    if text == "all":
        return list(ALL_TARGETS)
    aliases = {
        "antigravity": "antigravity",
        "agy": "antigravity",
        "claude": "claude",
        "claude-code": "claude",
        "claudecode": "claude",
        "codex": "codex",
        "chatgpt": "codex",
    }
    selected: list[str] = []
    for part in text.split(","):
        token = part.strip()
        if not token:
            continue
        if token not in aliases:
            raise ValueError(
                f"Unknown target '{token}'. Choose from: {', '.join(ALL_TARGETS)}, all."
            )
        canonical = aliases[token]
        if canonical not in selected:
            selected.append(canonical)
    if not selected:
        raise ValueError("No targets selected.")
    return selected


def venv_python_path(install_dir: Path) -> Path:
    if os.name == "nt":
        return install_dir / ".venv" / "Scripts" / "python.exe"
    return install_dir / ".venv" / "bin" / "python"


def ensure_prerequisites() -> None:
    if sys.version_info < (3, 11):
        raise RuntimeError(
            f"Python 3.11+ is required (found {sys.version_info.major}.{sys.version_info.minor})."
        )
    muse_path = shutil.which("muse")
    if muse_path:
        print(f"[ok]   Found muse: {muse_path}")
    else:
        print(
            "[warn] 'muse' was not found on PATH. The server will install, "
            "but run_muse_task requires Muse Code CLI on PATH at runtime."
        )


def copy_server_files(install_dir: Path, dry_run: bool) -> None:
    if install_dir.resolve() == SCRIPT_DIR.resolve():
        print(f"[ok]   Source and install dir match ({install_dir}); skipping file copy.")
        return
    print(f"[step] Copying server files to {install_dir}")
    if dry_run:
        for name in SERVER_FILES:
            print(f"       would copy {name}")
        return
    install_dir.mkdir(parents=True, exist_ok=True)
    for name in SERVER_FILES:
        src = SCRIPT_DIR / name
        if not src.exists():
            raise FileNotFoundError(f"Required file missing in installer folder: {src}")
        shutil.copy2(src, install_dir / name)


def setup_venv(install_dir: Path, dry_run: bool) -> Path:
    py_exe = venv_python_path(install_dir)
    if py_exe.exists():
        print(f"[ok]   Reusing existing virtual environment: {py_exe}")
    else:
        print(f"[step] Creating virtual environment in {install_dir / '.venv'}")
        if not dry_run:
            subprocess.run(
                [sys.executable, "-m", "venv", str(install_dir / ".venv")],
                check=True,
            )
    req_file = install_dir / "requirements.txt"
    print(f"[step] Installing dependencies from {req_file.name}")
    if not dry_run:
        subprocess.run(
            [str(py_exe), "-m", "pip", "install", "-r", str(req_file), "--quiet"],
            check=True,
        )
    return py_exe


def _update_json_mcp(
    config_path: Path,
    entry: dict[str, Any] | None,
    dry_run: bool,
    label: str,
) -> None:
    action = "Removing" if entry is None else "Registering"
    if not config_path.exists():
        if entry is None:
            print(f"[skip] {label}: {config_path} does not exist.")
            return
        data: dict[str, Any] = {}
    else:
        raw = config_path.read_text(encoding="utf-8")
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            raise ValueError(f"{label}: expected JSON object in {config_path}")

    servers = data.get("mcpServers")
    if entry is None:
        if not isinstance(servers, dict) or SERVER_NAME not in servers:
            print(f"[skip] {label}: '{SERVER_NAME}' not present in {config_path}.")
            return
        print(f"[step] {action} '{SERVER_NAME}' in {label} ({config_path})")
        backup = backup_file(config_path, dry_run)
        if backup:
            print(f"       backup: {backup}")
        if not dry_run:
            del servers[SERVER_NAME]
            serialized = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            json.loads(serialized)  # validate before write
            config_path.write_text(serialized, encoding="utf-8")
        return

    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers

    print(f"[step] {action} '{SERVER_NAME}' in {label} ({config_path})")
    backup = backup_file(config_path, dry_run)
    if backup:
        print(f"       backup: {backup}")
    if not dry_run:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        servers[SERVER_NAME] = entry
        serialized = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        json.loads(serialized)  # validate before write
        config_path.write_text(serialized, encoding="utf-8")


def _format_toml_string(value: str) -> str:
    """Use TOML literal single-quoted string when possible (clean Windows paths)."""
    if "'" not in value and "\n" not in value and "\r" not in value:
        return f"'{value}'"
    return json.dumps(value)


def _update_codex_toml(
    config_path: Path,
    py_exe: Path | None,
    server_py: Path | None,
    timeout_sec: int,
    dry_run: bool,
) -> None:
    if not config_path.exists():
        if py_exe is None:
            print(f"[skip] Codex: {config_path} does not exist.")
            return
        raw = ""
    else:
        raw = config_path.read_text(encoding="utf-8")

    if py_exe is None or server_py is None:
        if not CODEX_SECTION_RE.search(raw):
            print(f"[skip] Codex: '{SERVER_NAME}' not present in {config_path}.")
            return
        print(f"[step] Removing '{SERVER_NAME}' in Codex ({config_path})")
        backup = backup_file(config_path, dry_run)
        if backup:
            print(f"       backup: {backup}")
        if not dry_run:
            updated = CODEX_SECTION_RE.sub("", raw).rstrip() + "\n"
            tomllib.loads(updated)  # validate before write
            config_path.write_text(updated, encoding="utf-8")
        return

    block = (
        f"[mcp_servers.{SERVER_NAME}]\n"
        f"command = {_format_toml_string(str(py_exe))}\n"
        f"args = [{_format_toml_string(str(server_py))}]\n"
        f"startup_timeout_sec = {DEFAULT_STARTUP_TIMEOUT_SEC}\n"
        f"tool_timeout_sec = {timeout_sec}\n"
    )

    print(f"[step] Registering '{SERVER_NAME}' in Codex ({config_path})")
    backup = backup_file(config_path, dry_run)
    if backup:
        print(f"       backup: {backup}")

    if CODEX_SECTION_RE.search(raw):
        updated = CODEX_SECTION_RE.sub(lambda _: block + "\n", raw)
    else:
        stripped = raw.rstrip()
        updated = f"{stripped}\n\n{block}" if stripped else block

    # Validate TOML structure before writing to disk.
    tomllib.loads(updated)
    if not dry_run:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(updated, encoding="utf-8")


def register_clients(
    targets: list[str],
    home: Path,
    py_exe: Path,
    server_py: Path,
    timeout_sec: int,
    dry_run: bool,
) -> None:
    if "antigravity" in targets:
        _update_json_mcp(
            home / ".gemini" / "config" / "mcp_config.json",
            {
                "command": str(py_exe),
                "args": [str(server_py)],
                "timeoutSeconds": timeout_sec,
            },
            dry_run=dry_run,
            label="Antigravity",
        )
    if "claude" in targets:
        _update_json_mcp(
            home / ".claude.json",
            {
                "type": "stdio",
                "command": str(py_exe),
                "args": [str(server_py)],
                "timeout": timeout_sec * 1000,
            },
            dry_run=dry_run,
            label="Claude Code",
        )
    if "codex" in targets:
        _update_codex_toml(
            home / ".codex" / "config.toml",
            py_exe=py_exe,
            server_py=server_py,
            timeout_sec=timeout_sec,
            dry_run=dry_run,
        )


def unregister_clients(targets: list[str], home: Path, dry_run: bool) -> None:
    if "antigravity" in targets:
        _update_json_mcp(
            home / ".gemini" / "config" / "mcp_config.json",
            None,
            dry_run=dry_run,
            label="Antigravity",
        )
    if "claude" in targets:
        _update_json_mcp(
            home / ".claude.json",
            None,
            dry_run=dry_run,
            label="Claude Code",
        )
    if "codex" in targets:
        _update_codex_toml(
            home / ".codex" / "config.toml",
            py_exe=None,
            server_py=None,
            timeout_sec=DEFAULT_TIMEOUT_SEC,
            dry_run=dry_run,
        )


def run_verification(install_dir: Path, py_exe: Path) -> None:
    print("[step] Running unit tests (test_server.py)")
    subprocess.run(
        [str(py_exe), "-m", "unittest", "test_server", "-v"],
        cwd=str(install_dir),
        check=True,
    )

    print("[step] Verifying MCP stdio handshake (initialize + tools/list)")
    handshake_code = (
        "import json, subprocess, sys; "
        "p = subprocess.Popen([sys.argv[1], sys.argv[2]], stdin=subprocess.PIPE, "
        "stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8'); "
        "send = lambda m: (p.stdin.write(json.dumps(m) + '\\n'), p.stdin.flush()); "
        "recv = lambda: json.loads(p.stdout.readline()); "
        "send({'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2024-11-05','capabilities':{},'clientInfo':{'name':'installer','version':'1.0'}}}); "
        "init = recv(); "
        "send({'jsonrpc':'2.0','method':'notifications/initialized'}); "
        "send({'jsonrpc':'2.0','id':2,'method':'tools/list','params':{}}); "
        "tools = recv()['result']['tools']; "
        "p.stdin.close(); p.wait(timeout=10); "
        "assert 'result' in init, f'bad init: {init}'; "
        "assert len(tools) == 1 and tools[0]['name'] == 'run_muse_task', f'unexpected tools: {tools}'; "
        "print('[ok]   Handshake passed; single tool exposed: run_muse_task')"
    )
    subprocess.run(
        [str(py_exe), "-c", handshake_code, str(py_exe), str(install_dir / "server.py")],
        check=True,
    )


def apply_auto_delegate(install_dir: Path, py_exe: Path, mode: str, dry_run: bool) -> None:
    if mode == "keep":
        return
    print(f"[step] Setting proactive auto-delegation rules: {mode.upper()}")
    if dry_run:
        print(f"       would run toggle_auto_muse.py {mode}")
        return
    subprocess.run(
        [str(py_exe), str(install_dir / "toggle_auto_muse.py"), mode],
        check=True,
    )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Install or uninstall muse-mcp for Antigravity, Claude Code, and Codex/ChatGPT."
    )
    parser.add_argument(
        "--targets",
        default="all",
        help="Comma-separated clients: antigravity, claude, codex, or all (default: all).",
    )
    parser.add_argument(
        "--install-dir",
        type=Path,
        default=None,
        help="Target persistent install folder (default: ~/.mcp/muse-mcp).",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=DEFAULT_TIMEOUT_SEC,
        help=f"Client MCP tool timeout in seconds (default: {DEFAULT_TIMEOUT_SEC}).",
    )
    parser.add_argument(
        "--auto-delegate",
        choices=("keep", "on", "off"),
        default="keep",
        help="Optionally toggle selective auto-delegation rules in client instruction files.",
    )
    parser.add_argument(
        "--skip-tests",
        action="store_true",
        help="Skip unit tests and stdio handshake verification.",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove muse-mcp from selected client configs (and optionally delete --install-dir).",
    )
    parser.add_argument(
        "--remove-dir",
        action="store_true",
        help="With --uninstall, also delete the install directory.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show planned actions without modifying any files.",
    )
    args = parser.parse_args(argv)

    home = Path.home()
    install_dir = (args.install_dir or (home / ".mcp" / SERVER_NAME)).resolve()
    targets = parse_targets(args.targets)

    if args.dry_run:
        print("[mode] DRY RUN — no files will be modified.")

    if args.uninstall:
        unregister_clients(targets, home=home, dry_run=args.dry_run)
        if args.auto_delegate == "off" and (install_dir / "toggle_auto_muse.py").exists():
            apply_auto_delegate(install_dir, Path(sys.executable), "off", dry_run=args.dry_run)
        if args.remove_dir:
            if install_dir.exists():
                print(f"[step] Removing install directory: {install_dir}")
                if not args.dry_run:
                    shutil.rmtree(install_dir)
            else:
                print(f"[skip] Install directory does not exist: {install_dir}")
        print("[done] Uninstall complete. Restart affected clients to apply.")
        return 0

    if args.timeout_seconds < 60:
        raise ValueError("--timeout-seconds must be at least 60.")

    ensure_prerequisites()
    copy_server_files(install_dir, dry_run=args.dry_run)
    py_exe = setup_venv(install_dir, dry_run=args.dry_run)
    server_py = install_dir / "server.py"

    register_clients(
        targets=targets,
        home=home,
        py_exe=py_exe,
        server_py=server_py,
        timeout_sec=args.timeout_seconds,
        dry_run=args.dry_run,
    )

    if not args.dry_run and not args.skip_tests:
        run_verification(install_dir, py_exe)

    apply_auto_delegate(install_dir, py_exe, args.auto_delegate, dry_run=args.dry_run)

    print("")
    print("[done] muse-mcp installation complete!")
    print(f"       Install dir : {install_dir}")
    print(f"       Targets     : {', '.join(targets)}")
    print("       Next step   : Restart/reload each configured client to load muse-mcp.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except Exception as exc:
        print(f"[error] {exc}", file=sys.stderr)
        raise SystemExit(1)
