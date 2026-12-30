"""Minimal local stdio MCP server wrapping `muse exec` for Codex and Antigravity."""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt

from mcp.server.mcpserver import MCPServer

# Locked Muse configuration (never exposed as tool parameters).
LOCKED_MODEL = "muse-ember-1.1"
LOCKED_REASONING_EFFORT = "max"
LOCKED_CONTRIBUTOR_MODE = "off"

MIN_MAX_STEPS = 30
MAX_MAX_STEPS = 100
DEFAULT_MAX_STEPS = 30

MIN_TIMEOUT_SECONDS = 600
MAX_TIMEOUT_SECONDS = 1800
DEFAULT_TIMEOUT_SECONDS = 600

MAX_CONCURRENT_RUNS = 5
MAX_FINAL_MESSAGE_CHARS = 12000
MAX_ERROR_TAIL_CHARS = 3000
MAX_CHANGED_FILES = 50
TOOLCHAIN_CACHE_TTL_SECONDS = 300
LOCK_DIR = Path(tempfile.gettempdir()) / "muse-mcp-locks"
RATE_LIMIT_FILE_NAME = "rate_limit.json"

TOOLCHAIN_PROBES = ("go", "gcc", "flutter", "dart", "python", "node")
_toolchain_cache: tuple[float, str] | None = None

SCOPE_REMINDER = (
    "\n\n---\n"
    "Scope constraint: Only modify files inside the current repository working directory (`cwd`). "
    "Do not touch files outside `cwd` or run destructive Git commands (e.g., reset --hard, clean -fdx, force push).\n"
    "Verification rule: If you edit any file after your last test/lint/build command, you MUST re-run the "
    "affected verification command(s) before finishing, or explicitly list the skipped check and reason under "
    "`unverified`. Never fall back to generic production env vars (e.g., `DATABASE_URL`) in tests when a "
    "dedicated test env var (e.g., `TEST_DATABASE_URL`) is absent.\n"
    "Final summary format: End your response with a single fenced ```json block matching:\n"
    "```json\n"
    '{"commands_run":[{"cmd":"...","exit":0,"summary":"..."}],"edited_after_last_test":false,"unverified":[]}\n'
    "```\n"
)

FENCED_JSON_RE = re.compile(r"```json\s*(.*?)\s*```", flags=re.DOTALL | re.IGNORECASE)
RATE_LIMIT_PATTERN = re.compile(
    r"(?:\b429\b|rate[ _-]?limit|too many requests|quota exceeded)",
    flags=re.IGNORECASE,
)
ISO_UTC_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))\b"
)

mcp = MCPServer("muse-mcp")


def clamp_int(value: int, low: int, high: int) -> int:
    """Clamp an integer to the inclusive range [low, high]."""
    return max(low, min(high, int(value)))


def truncate_head(text: str, limit: int) -> str:
    """Keep the first `limit` characters and append a truncation note if trimmed."""
    text = text.strip()
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:limit]}\n\n[truncated: {omitted} characters omitted]"


def truncate_tail(text: str, limit: int) -> str:
    """Keep the last `limit` characters and prepend a truncation note if trimmed."""
    text = text.strip()
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"[truncated: {omitted} leading characters omitted]\n{text[-limit:]}"


def run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run a short git command safely with stdin closed."""
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )


def preflight_check(
    cwd: str,
    allow_dirty: bool = False,
) -> tuple[Path | None, bool, str, str | None]:
    """Validate target directory.

    - Missing or non-directory `cwd`: blocked.
    - Non-Git directory: allowed with a warning (no git safety checks or diff summary).
    - Git repository with dirty working tree: blocked unless `allow_dirty=True` (proceeds with warning).

    Returns (resolved_path, is_git_repo, warning, error_message).
    """
    if not cwd or not cwd.strip():
        return None, False, "", "cwd is required."

    target = Path(cwd)
    if not target.exists():
        return None, False, "", f"cwd does not exist: {cwd}"
    if not target.is_dir():
        return None, False, "", f"cwd is not a directory: {cwd}"

    try:
        toplevel = run_git(["rev-parse", "--show-toplevel"], target)
    except FileNotFoundError:
        return (
            target.resolve(),
            False,
            "git executable not found on PATH; proceeding without git safety checks or diff summary.",
            None,
        )
    except subprocess.TimeoutExpired:
        return None, False, "", "git rev-parse timed out."

    if toplevel.returncode != 0:
        return (
            target.resolve(),
            False,
            "cwd is not a Git repository; proceeding without git safety checks or diff summary.",
            None,
        )

    try:
        status = run_git(["status", "--porcelain"], target)
    except subprocess.TimeoutExpired:
        return None, True, "", "git status timed out."

    if status.returncode != 0:
        detail = (status.stderr or status.stdout).strip()
        return None, True, "", f"git status failed: {detail}"

    if status.stdout.strip():
        if allow_dirty:
            return (
                target.resolve(),
                True,
                "Git working tree is dirty; proceeding because allow_dirty=True.",
                None,
            )
        return (
            None,
            True,
            "",
            "Git working tree is dirty. Commit, stash, use a clean Git worktree, or pass allow_dirty=True before calling run_muse_task.",
        )

    return target.resolve(), True, "", None


def _ms_to_iso_utc(value: Any) -> str | None:
    if not isinstance(value, (int, float)) or value <= 0:
        return None
    try:
        return (
            dt.datetime.fromtimestamp(value / 1000.0, tz=dt.timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%SZ")
        )
    except (OverflowError, OSError, ValueError):
        return None


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _format_iso_utc(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def detect_local_toolchains(force_refresh: bool = False) -> str:
    """Detect common local toolchains via PATH (cached briefly to avoid per-call overhead)."""
    global _toolchain_cache
    now = time.monotonic()
    if (
        not force_refresh
        and _toolchain_cache is not None
        and (now - _toolchain_cache[0]) < TOOLCHAIN_CACHE_TTL_SECONDS
    ):
        return _toolchain_cache[1]

    present: list[str] = []
    missing: list[str] = []
    try:
        for tool in TOOLCHAIN_PROBES:
            if shutil.which(tool):
                present.append(tool)
            elif tool == "gcc":
                missing.append("gcc (go test -race / CGO unavailable)")
            else:
                missing.append(tool)
    except Exception:
        summary = "Detected local toolchains: unavailable (probe failed)"
        _toolchain_cache = (now, summary)
        return summary

    parts = [f"present=[{', '.join(present) or 'none'}]"]
    if missing:
        parts.append(f"missing=[{', '.join(missing)}]")
    summary = "Detected local toolchains: " + "; ".join(parts)
    _toolchain_cache = (now, summary)
    return summary


def build_wrapper_prompt(prompt: str) -> str:
    """Build the UTF-8 wrapper prompt sent to Muse via --prompt-file."""
    toolchains_line = detect_local_toolchains()
    return f"{prompt}{SCOPE_REMINDER}{toolchains_line}\n"


def _rate_limit_file() -> Path:
    return LOCK_DIR / RATE_LIMIT_FILE_NAME


def is_rate_limit_error(text: str) -> bool:
    """Return True if error text indicates an HTTP 429 / quota / rate-limit failure."""
    return bool(text and RATE_LIMIT_PATTERN.search(text))


def parse_rate_limit_reset_at(text: str) -> str | None:
    """Extract the first ISO-8601 UTC reset timestamp from error text, if present."""
    if not text:
        return None
    for match in ISO_UTC_RE.finditer(text):
        raw = match.group(1)
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            parsed = dt.datetime.fromisoformat(normalized)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return _format_iso_utc(parsed)
    return None


def record_rate_limit_cooldown(reset_at_iso: str, reason: str) -> None:
    """Atomically persist a cross-process 429 cooldown timestamp."""
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "rate_limited_until": reset_at_iso,
        "recorded_at": _format_iso_utc(_utcnow()),
        "reason": truncate_tail(reason, 400),
    }
    target = _rate_limit_file()
    tmp_path = target.with_name(f".rate_limit.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp_path, target)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def check_rate_limit_cooldown(now: dt.datetime | None = None) -> tuple[str | None, str]:
    """Check whether a persisted 429 cooldown is currently active.

    Returns (reset_at_iso, reason) if active, or (None, "") if clear/expired.
    """
    path = _rate_limit_file()
    if not path.exists():
        return None, ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        reset_raw = str(data.get("rate_limited_until") or "")
        if not reset_raw:
            return None, ""
        normalized = reset_raw[:-1] + "+00:00" if reset_raw.endswith("Z") else reset_raw
        until = dt.datetime.fromisoformat(normalized)
        if until.tzinfo is None:
            until = until.replace(tzinfo=dt.timezone.utc)
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return None, ""

    current = now or _utcnow()
    if current < until:
        return _format_iso_utc(until), str(data.get("reason") or "")

    # Expired cooldown: clean up best-effort.
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    return None, ""


def _parse_changed_files(porcelain_output: str) -> list[dict[str, str]]:
    """Convert `git status --porcelain` lines into compact {path, change} entries."""
    items: list[dict[str, str]] = []
    for line in porcelain_output.splitlines():
        if len(line) < 4:
            continue
        code = line[:2].strip() or line[:2]
        path_part = line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        items.append({"path": path_part, "change": code})
        if len(items) >= MAX_CHANGED_FILES:
            break
    return items


def _cap_lines(text: str, limit: int) -> str:
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    if len(lines) <= limit:
        return "\n".join(lines)
    omitted = len(lines) - limit
    return "\n".join(lines[:limit]) + f"\n[truncated: {omitted} more lines omitted]"


def collect_git_details(cwd: Path) -> tuple[str, str, list[dict[str, str]], str]:
    """Collect post-run git status --short, diff --stat, changed_files, and diff --numstat."""
    status_short = ""
    diff_stat = ""
    changed_files: list[dict[str, str]] = []
    diff_numstat = ""
    try:
        st = run_git(["status", "--short"], cwd)
        if st.returncode == 0:
            status_short = st.stdout.strip()
    except Exception:
        pass
    try:
        por = run_git(["status", "--porcelain"], cwd)
        if por.returncode == 0:
            changed_files = _parse_changed_files(por.stdout)
    except Exception:
        pass
    try:
        df = run_git(["diff", "--stat"], cwd)
        if df.returncode == 0:
            diff_stat = df.stdout.strip()
    except Exception:
        pass
    try:
        ns = run_git(["diff", "--numstat"], cwd)
        if ns.returncode == 0:
            diff_numstat = _cap_lines(ns.stdout, MAX_CHANGED_FILES)
    except Exception:
        pass
    return status_short, diff_stat, changed_files, diff_numstat


def collect_git_summary(cwd: Path) -> tuple[str, str]:
    """Collect compact post-run git status --short and git diff --stat."""
    status_short, diff_stat, _, _ = collect_git_details(cwd)
    return status_short, diff_stat


def resolve_muse_executable() -> str | None:
    """Resolve the muse executable from PATH."""
    return shutil.which("muse")


def build_muse_command(muse_path: str, muse_args: list[str]) -> list[str] | str:
    """Build a safe subprocess command for muse, handling Windows .cmd/.bat shims.

    Avoids passing unescaped shell strings by quoting with subprocess.list2cmdline
    when dispatching through cmd.exe /d /s /c.
    """
    ext = Path(muse_path).suffix.lower()
    if os.name == "nt" and ext in (".cmd", ".bat"):
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        inner = subprocess.list2cmdline([muse_path, *muse_args])
        return f'"{comspec}" /d /s /c "{inner}"'
    return [muse_path, *muse_args]


def kill_process_tree(pid: int) -> None:
    """Force-kill a process and its entire child tree on Windows (or best-effort fallback)."""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def _extract_usage_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract compact token and allowance telemetry from Muse's run.usage event."""
    models = payload.get("models")
    first_model = models[0] if isinstance(models, list) and models and isinstance(models[0], dict) else {}
    usage: dict[str, Any] = {
        "input_tokens": first_model.get("input_tokens"),
        "cached_tokens": first_model.get("cached_tokens"),
        "output_tokens": first_model.get("output_tokens"),
        "reasoning_tokens": first_model.get("reasoning_tokens"),
        "calls": payload.get("calls"),
        "completed_calls": payload.get("completed_calls"),
        "failed_calls": payload.get("failed_calls"),
    }
    allowance = payload.get("allowance")
    if isinstance(allowance, dict):
        window = allowance.get("window") if isinstance(allowance.get("window"), dict) else {}
        weekly = allowance.get("weekly") if isinstance(allowance.get("weekly"), dict) else {}
        usage["allowance"] = {
            "window_used_percent": window.get("used_percent"),
            "window_resets_at": _ms_to_iso_utc(window.get("resets_at_ms")),
            "weekly_used_percent": weekly.get("used_percent"),
            "weekly_resets_at": _ms_to_iso_utc(weekly.get("resets_at_ms")),
        }
    return usage


def parse_muse_summary_block(final_message: str) -> tuple[dict[str, Any] | None, str]:
    """Defensively parse the trailing fenced ```json summary block from Muse's response.

    Returns (parsed_summary_or_None, non_fatal_warning).
    """
    matches = list(FENCED_JSON_RE.finditer(final_message or ""))
    if not matches:
        return None, "parsed_summary missing from final_message (expected trailing ```json block)."
    raw_json = matches[-1].group(1)
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return None, "parsed_summary JSON block was malformed; continuing with raw final_message."
    if not isinstance(data, dict):
        return None, "parsed_summary JSON block was not an object; continuing with raw final_message."

    commands_run = data.get("commands_run")
    edited_after = data.get("edited_after_last_test")
    unverified = data.get("unverified")
    if (
        not isinstance(commands_run, list)
        or not isinstance(edited_after, bool)
        or not isinstance(unverified, list)
    ):
        return (
            None,
            "parsed_summary JSON block missing expected keys (commands_run, edited_after_last_test, unverified).",
        )
    return (
        {
            "commands_run": commands_run,
            "edited_after_last_test": edited_after,
            "unverified": [str(item) for item in unverified],
        },
        "",
    )


def parse_muse_jsonl_detailed(raw_stdout: str) -> tuple[str, str, bool, dict[str, Any] | None]:
    """Filter Muse JSONL stdout into (final_message, error_text, has_terminal_failure, usage).

    Verified Muse Code 1.5.4 event schema:
    - Terminal event: payload_type starts with "run.terminal." (e.g., "run.terminal.completed"),
      payload = {"kind": "run_terminal", "terminal": "completed" | ..., "text": str, "reason": str | None}
    - Streaming fallback: payload_type == "run.output.delta",
      payload = {"kind": "run_output_delta", "text": str}
    - Usage telemetry: payload_type == "run.usage", payload = {"kind": "run_usage", ...}
    All intermediate task lifecycle, tool results, and non-JSON banner lines are ignored.
    """
    terminal_text: str | None = None
    terminal_error: str | None = None
    terminal_failed = False
    delta_chunks: list[str] = []
    error_lines: list[str] = []
    usage: dict[str, Any] | None = None

    for line in raw_stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            continue

        if not isinstance(event, dict):
            continue

        payload_type = str(event.get("payload_type") or "")
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue

        if payload_type.startswith("run.terminal.") or payload.get("kind") == "run_terminal":
            terminal_status = str(payload.get("terminal") or "").lower()
            text = payload.get("text")
            reason = payload.get("reason")
            error_obj = payload.get("error")

            if isinstance(text, str) and text.strip():
                terminal_text = text

            if payload_type != "run.terminal.completed" or (
                terminal_status and terminal_status != "completed"
            ):
                terminal_failed = True
                parts = []
                if terminal_status:
                    parts.append(f"terminal={terminal_status}")
                if reason:
                    parts.append(str(reason))
                if error_obj:
                    parts.append(str(error_obj))
                if parts:
                    terminal_error = "; ".join(parts)

        elif payload_type == "run.output.delta" or payload.get("kind") == "run_output_delta":
            chunk = payload.get("text")
            if isinstance(chunk, str):
                delta_chunks.append(chunk)

        elif payload_type == "run.usage" or payload.get("kind") == "run_usage":
            usage = _extract_usage_summary(payload)

        elif "error" in payload_type.lower() or payload.get("kind") in ("error", "run_error"):
            msg = payload.get("message") or payload.get("error") or payload.get("reason")
            if msg:
                error_lines.append(str(msg))

    if terminal_text is not None:
        final_message = terminal_text
    elif delta_chunks:
        final_message = "".join(delta_chunks)
    else:
        final_message = ""

    err_parts = []
    if terminal_error:
        err_parts.append(terminal_error)
    err_parts.extend(error_lines)
    error_text = "\n".join(err_parts).strip()

    return final_message, error_text, terminal_failed, usage


def parse_muse_jsonl(raw_stdout: str) -> tuple[str, str, bool]:
    """Backwards-compatible wrapper returning (final_message, error_text, has_terminal_failure)."""
    final_message, error_text, terminal_failed, _ = parse_muse_jsonl_detailed(raw_stdout)
    return final_message, error_text, terminal_failed


def _blocked_response(
    message: str,
    *,
    status: str = "blocked_preflight",
    error_kind: str = "blocked_preflight",
    rate_limit_reset_at: str | None = None,
    duration_seconds: float = 0.0,
) -> dict[str, Any]:
    return {
        "status": status,
        "error_kind": error_kind,
        "rate_limit_reset_at": rate_limit_reset_at,
        "exit_code": None,
        "duration_seconds": round(duration_seconds, 2),
        "final_message": "",
        "parsed_summary": None,
        "usage": None,
        "git_status_short": "",
        "git_diff_stat": "",
        "changed_files": [],
        "git_diff_numstat": "",
        "warning": "",
        "error_tail": truncate_tail(message, MAX_ERROR_TAIL_CHARS),
    }


def _try_acquire_file_lock(lock_path: Path) -> Any | None:
    """Attempt a non-blocking exclusive byte-range lock; return open handle or None."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")
    try:
        fh.seek(0)
        if lock_path.stat().st_size == 0:
            fh.write(b"1")
            fh.flush()
            fh.seek(0)
        if os.name == "nt":
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        return fh
    except OSError:
        fh.close()
        return None


def _release_file_lock(fh: Any | None) -> None:
    """Release a lock handle acquired by _try_acquire_file_lock."""
    if fh is None:
        return
    try:
        if os.name == "nt":
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    finally:
        try:
            fh.close()
        except OSError:
            pass


@contextlib.contextmanager
def acquire_run_guards(
    repo_path: Path,
    read_only: bool,
    allow_concurrent_writes: bool = False,
):
    """Acquire a global concurrency slot (max 5) and, for writes, a per-cwd lock.

    Passing `allow_concurrent_writes=True` skips only the per-cwd lock; the global
    cap of MAX_CONCURRENT_RUNS still applies.

    Yields None on success, or an error message string if blocked.
    """
    slot_fh = None
    cwd_fh = None
    try:
        for idx in range(MAX_CONCURRENT_RUNS):
            candidate = _try_acquire_file_lock(LOCK_DIR / f"slot_{idx}.lock")
            if candidate is not None:
                slot_fh = candidate
                break

        if slot_fh is None:
            yield (
                f"Maximum concurrent Muse runs ({MAX_CONCURRENT_RUNS}) reached. "
                "Retry after an active run finishes."
            )
            return

        if not read_only and not allow_concurrent_writes:
            norm = str(repo_path.resolve()).casefold().encode("utf-8")
            cwd_hash = hashlib.sha256(norm).hexdigest()[:16]
            cwd_fh = _try_acquire_file_lock(LOCK_DIR / f"cwd_{cwd_hash}.lock")
            if cwd_fh is None:
                yield (
                    f"Another write-enabled Muse task is already running in {repo_path}. "
                    "Wait for it to finish, use read_only=True, use a separate Git worktree, "
                    "or pass allow_concurrent_writes=True."
                )
                return

        yield None
    finally:
        _release_file_lock(cwd_fh)
        _release_file_lock(slot_fh)


def validate_images(images: list[str] | None) -> tuple[list[str], str | None]:
    """Validate optional local image paths for Muse's --image flag."""
    if not images:
        return [], None
    resolved: list[str] = []
    for raw in images:
        if not raw or not raw.strip():
            return [], "Image path cannot be empty."
        p = Path(raw)
        if not p.exists():
            return [], f"Image file does not exist: {raw}"
        if not p.is_file():
            return [], f"Image path is not a file: {raw}"
        resolved.append(str(p.resolve()))
    return resolved, None


def _execute_muse(
    prompt: str,
    cwd: str,
    max_steps: int = DEFAULT_MAX_STEPS,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    read_only: bool = False,
    images: list[str] | None = None,
    allow_dirty: bool = False,
    allow_concurrent_writes: bool = False,
) -> dict[str, Any]:
    """Core implementation of run_muse_task (separated for straightforward unit testing)."""
    started_at = time.monotonic()

    cooldown_reset, cooldown_reason = check_rate_limit_cooldown()
    if cooldown_reset:
        msg = f"Muse quota cooldown active until {cooldown_reset}; skipping doomed run."
        if cooldown_reason:
            msg = f"{msg}\n{cooldown_reason}"
        return _blocked_response(
            msg,
            status="rate_limited",
            error_kind="rate_limit_429",
            rate_limit_reset_at=cooldown_reset,
            duration_seconds=time.monotonic() - started_at,
        )

    repo_path, is_git_repo, warning, preflight_error = preflight_check(
        cwd, allow_dirty=allow_dirty
    )
    if preflight_error or repo_path is None:
        return _blocked_response(
            preflight_error or "Pre-flight check failed.",
            duration_seconds=time.monotonic() - started_at,
        )

    image_paths, image_error = validate_images(images)
    if image_error:
        return _blocked_response(
            image_error,
            duration_seconds=time.monotonic() - started_at,
        )

    muse_path = resolve_muse_executable()
    if not muse_path:
        return _blocked_response(
            "muse executable not found on PATH.",
            duration_seconds=time.monotonic() - started_at,
        )

    warnings: list[str] = [warning] if warning else []
    if allow_concurrent_writes and not read_only:
        warnings.append(
            "Per-cwd write lock bypassed because allow_concurrent_writes=True; concurrent edits in the same folder may collide."
        )

    clamped_steps = clamp_int(max_steps, MIN_MAX_STEPS, MAX_MAX_STEPS)
    clamped_timeout = clamp_int(timeout_seconds, MIN_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS)

    with acquire_run_guards(
        repo_path,
        read_only=read_only,
        allow_concurrent_writes=allow_concurrent_writes,
    ) as guard_error:
        if guard_error:
            return _blocked_response(
                guard_error,
                duration_seconds=time.monotonic() - started_at,
            )

        prompt_file_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                suffix=".txt",
                prefix="muse_prompt_",
                delete=False,
            ) as tf:
                tf.write(build_wrapper_prompt(prompt))
                prompt_file_path = tf.name

            muse_args = [
                "exec",
                "--model",
                LOCKED_MODEL,
                "--reasoning-effort",
                LOCKED_REASONING_EFFORT,
                "--contributor-mode",
                LOCKED_CONTRIBUTOR_MODE,
                "--disable-sandbox",
                "--disable-approval",
                "--trust-workspace",
                "--no-session-log",
                "--max-model-steps",
                str(clamped_steps),
                "--prompt-file",
                prompt_file_path,
                "--json",
            ]
            if read_only:
                muse_args.append("--disable-write")
            for img in image_paths:
                muse_args.extend(["--image", img])

            cmd = build_muse_command(muse_path, muse_args)

            proc = subprocess.Popen(
                cmd,
                cwd=str(repo_path),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
            )

            try:
                stdout, stderr = proc.communicate(timeout=clamped_timeout)
            except subprocess.TimeoutExpired:
                kill_process_tree(proc.pid)
                try:
                    stdout, stderr = proc.communicate(timeout=10)
                except Exception:
                    stdout, stderr = "", ""
                final_msg, parsed_err, _, usage = parse_muse_jsonl_detailed(stdout or "")
                git_status_short, git_diff_stat, changed_files, git_diff_numstat = (
                    collect_git_details(repo_path) if is_git_repo else ("", "", [], "")
                )
                err_source = "\n".join(p for p in [parsed_err, stderr or ""] if p.strip())
                timeout_note = (
                    f"Muse execution timed out after {clamped_timeout}s; process tree killed."
                )
                if err_source:
                    timeout_note = f"{timeout_note}\n{err_source}"
                return {
                    "status": "timeout",
                    "error_kind": "timeout",
                    "rate_limit_reset_at": None,
                    "exit_code": None,
                    "duration_seconds": round(time.monotonic() - started_at, 2),
                    "final_message": truncate_head(final_msg, MAX_FINAL_MESSAGE_CHARS),
                    "parsed_summary": None,
                    "usage": usage,
                    "git_status_short": git_status_short,
                    "git_diff_stat": git_diff_stat,
                    "changed_files": changed_files,
                    "git_diff_numstat": git_diff_numstat,
                    "warning": "\n".join(warnings),
                    "error_tail": truncate_tail(timeout_note, MAX_ERROR_TAIL_CHARS),
                }

            exit_code = proc.returncode
            final_msg, parsed_err, terminal_failed, usage = parse_muse_jsonl_detailed(stdout or "")
            git_status_short, git_diff_stat, changed_files, git_diff_numstat = (
                collect_git_details(repo_path) if is_git_repo else ("", "", [], "")
            )

            succeeded = exit_code == 0 and not terminal_failed
            parsed_summary: dict[str, Any] | None = None
            if succeeded:
                parsed_summary, summary_warning = parse_muse_summary_block(final_msg)
                if summary_warning:
                    warnings.append(summary_warning)
                return {
                    "status": "ok",
                    "error_kind": None,
                    "rate_limit_reset_at": None,
                    "exit_code": exit_code,
                    "duration_seconds": round(time.monotonic() - started_at, 2),
                    "final_message": truncate_head(final_msg, MAX_FINAL_MESSAGE_CHARS),
                    "parsed_summary": parsed_summary,
                    "usage": usage,
                    "git_status_short": git_status_short,
                    "git_diff_stat": git_diff_stat,
                    "changed_files": changed_files,
                    "git_diff_numstat": git_diff_numstat,
                    "warning": "\n".join(warnings),
                    "error_tail": "",
                }

            err_source = "\n".join(p for p in [parsed_err, stderr or ""] if p.strip())
            reset_at: str | None = None
            error_kind = "nonzero_exit"
            if is_rate_limit_error(err_source) or is_rate_limit_error(final_msg):
                error_kind = "rate_limit_429"
                reset_at = parse_rate_limit_reset_at(err_source) or parse_rate_limit_reset_at(
                    final_msg
                )
                if reset_at:
                    record_rate_limit_cooldown(reset_at, err_source or final_msg)

            return {
                "status": "rate_limited" if error_kind == "rate_limit_429" else "error",
                "error_kind": error_kind,
                "rate_limit_reset_at": reset_at,
                "exit_code": exit_code,
                "duration_seconds": round(time.monotonic() - started_at, 2),
                "final_message": truncate_head(final_msg, MAX_FINAL_MESSAGE_CHARS),
                "parsed_summary": None,
                "usage": usage,
                "git_status_short": git_status_short,
                "git_diff_stat": git_diff_stat,
                "changed_files": changed_files,
                "git_diff_numstat": git_diff_numstat,
                "warning": "\n".join(warnings),
                "error_tail": truncate_tail(err_source, MAX_ERROR_TAIL_CHARS),
            }
        except Exception as exc:
            return _blocked_response(
                f"Internal error in muse-mcp: {exc}",
                status="error",
                error_kind="internal_error",
                duration_seconds=time.monotonic() - started_at,
            )
        finally:
            if prompt_file_path:
                try:
                    os.unlink(prompt_file_path)
                except OSError:
                    pass


@mcp.tool(structured_output=False)
def run_muse_task(
    prompt: str,
    cwd: str,
    max_steps: int = DEFAULT_MAX_STEPS,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    read_only: bool = False,
    images: list[str] | None = None,
    allow_dirty: bool = False,
    allow_concurrent_writes: bool = False,
) -> str:
    """Run a bounded non-interactive Muse Code task inside a target directory.

    If `cwd` is a Git repository, its working tree must be clean (otherwise returns
    `status: "blocked_preflight"`), unless `allow_dirty=True` is passed. If `cwd` is
    not a Git repository, proceeds with a warning and leaves `git_status_short`/
    `git_diff_stat` empty.

    Concurrency guards (cross-process across Codex and Antigravity):
    - Global limit: at most 5 simultaneous Muse runs (always enforced).
    - Write tasks (`read_only=False`): locked per `cwd` so two writers cannot collide
      in the same folder. Use separate Git worktrees for parallel edits, or pass
      `allow_concurrent_writes=True` to bypass only the per-cwd lock (with warning).
    - Read-only tasks (`read_only=True`): passes `--disable-write` and allows parallel
      runs in the same folder.

    Model (`muse-ember-1.1`), reasoning effort (`max`), contributor mode (`off`),
    no-session-log, trust-workspace, disabled sandbox, and disabled approvals are
    locked server-side.

    Returns a single JSON object containing status, error_kind, rate_limit_reset_at,
    exit_code, duration_seconds, final_message, parsed_summary (best-effort), usage
    (tokens/allowance from run.usage when present), git_status_short, git_diff_stat,
    changed_files, git_diff_numstat, warning, and error_tail.

    Cross-process 429 cooldowns are persisted in the shared lock directory so
    subsequent calls fail fast with `status: "rate_limited"` until reset time.

    IMPORTANT: Do not trust `status: "ok"` alone—always review `git diff` (when in
    a Git repo) and run project tests/builds to verify Muse's changes.

    Args:
        prompt: Bounded task instructions, acceptance criteria, and which files/directories Muse may modify.
        cwd: Absolute path to the target directory (Git repo must be clean unless `allow_dirty=True`; non-Git proceeds with warning).
        max_steps: Cap on model steps (default 30, clamped server-side to 30..100). Do not set below 30; values below 30 are raised to 30. Use 30 for routine tasks/audits, higher for larger edits.
        timeout_seconds: Hard timeout in seconds (default 600, clamped server-side to 600..1800). Do not set a timeout smaller than 600; values below 600 are raised to 600. Use ~600 for routine tasks, ~900-1800 for larger edits.
        read_only: When True, passes `--disable-write` and bypasses the per-cwd write lock (safe for parallel reviews/analysis).
        images: Optional list of local image file paths attached via repeatable `--image <PATH>`.
        allow_dirty: Bypass the dirty Git working tree preflight check (default False). Adds a warning; only use when intentionally running on uncommitted changes.
        allow_concurrent_writes: Bypass the per-cwd exclusive write lock (default False). Adds a warning; global cap of 5 still applies. Only use when parallel writes touch strictly disjoint files.
    """
    return json.dumps(
        _execute_muse(
            prompt=prompt,
            cwd=cwd,
            max_steps=max_steps,
            timeout_seconds=timeout_seconds,
            read_only=read_only,
            images=images,
            allow_dirty=allow_dirty,
            allow_concurrent_writes=allow_concurrent_writes,
        ),
        ensure_ascii=False,
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
